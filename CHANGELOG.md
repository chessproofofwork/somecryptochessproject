# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
semantic versioning. Versions before 0.3.0 predate this file; their contents are
not itemised here.

## [0.80.13] - 2026-12-30

The epoch focus was read off the pool's own composition, and the pool is not a
closed set. `current // availability_lead % len(variants)` counted the variants
that happened to be in *this node's* mempool, so one availability from a token
nobody had heard of shifted the turn for every node that saw it, a variant
dropped out of the list when its last pending transaction was mined, and the
period was `availability_lead * N`: at forty token variants a weighed roster
waited eleven days for its turn, and the replay with forty variants completed no
standard seat in six epochs. A large miner fleet plus many variants is an uneven
traffic pattern, not an attack, and it was enough. The turn is now a function of
the chain; the weighed variant has a floor; and the priority ladder behind the
focus is what it is written as.

### Fixed

- **The band of variants that can claim the focus is bounded by the pairing rule**
  (`sccp.chain.mempool._epoch_focus`): a candidate has to field two seats for one
  epoch, so a single-seat variant can no longer take the turn and spend half of it
  on a seat that cannot become a game. Seats are grouped by the variant and the
  epoch each is *aimed* at -- `current + 1` when its availability is on chain, and
  any epoch in `[current + availability_lead, current + availability_lead +
  availability_grace_epochs]` when it is still committing, which also closes the
  gap between the focus and the reveal window a late commitment is legal in.
- **The turn is read from the chain, not counted in the pool**
  (`sccp.chain.mempool._served_memory`): the focus goes to the candidate that has
  waited longest since it last held a seat, read as it stood when the turn began
  (`(current // lead) * lead`) and taken from the epoch records and landed reveals
  -- never from how many variants the pool happens to hold, so membership churn
  cannot move it. A variant that has never held a seat outranks one that has,
  which is how a variant left off the roster comes back.
- **The weighed roster has a floor** (`sccp.chain.mempool._weighed_short`): while
  standard chess has fewer seats ready for the next roster than
  `2 * ceil(epoch_length * k_min / rounds_per_epoch)` -- eight on mainnet, capped
  at the `epoch_length // 2` seats a proofless epoch can carry at all -- the focus
  stays with it. A token win weighs nothing, so a chain whose heartbeat slots go
  to tokens while standard is short never regains the capacity that would let
  tokens ride in a proof-carrying block. The floor yields to a pair already in
  flight: the turn that seeded a pair is the turn that has to land it.
- **Standard's seats outrank a token crowd outside the focus**
  (`_variant_priority`): the ladder is window-closing work and the focused pair,
  then the weighed variant's roster work, then any other variant's, then ordinary
  traffic. A token variant used to share the flat rank-1 priority with standard,
  which is what let an unbounded crowd dilute the weighed roster's leftovers to
  nothing.
- **A full pool evicts traffic before roster work** (`Mempool._evictable`): a
  queue whose head is an availability or a reveal is evicted only after every
  queue of ordinary traffic is gone. Ranking by fee alone put the seat's
  minimum-fee availability first overboard -- the whole epoch for a transaction a
  selection-time focus can no longer see.
- `tests/unit/test_chain_mempool.py`: the forty-variant stress shape as a
  twenty-slot replay (standard must complete a pair in every epoch and the turn
  must rotate), the chain-memory turn, the single-seat variant, a grace-window
  commitment, the priority ladder, and the byte cap.

## [0.80.12] - 2026-12-29

A variant that lost one epoch's five slots never got them back. The pool's focus
went to the two seats that could still finish -- and those were the two that had
just finished, because the seat an epoch completes is the seat that wins the next
epoch's focus. A variant that fell off the roster was then the variant with
nothing ready, so the focus never came back to it: the standard seats lost one
epoch to the Chess960 seats at testnet epoch 53 and from epoch 54 on every block
was a proofless heartbeat whose single slot went to a Chess960 availability. No
weighed proof was won again, and the finality checkpoint's `total_weight` stayed
at zero, because a Chess960 win weighs nothing. The turn is a rotation now, and
the handover no longer breaks the pair that holds it.

### Fixed

- **The epoch's focus rotates instead of always going to the variant that is
  ahead** (`sccp.chain.mempool._epoch_focus`): the variant holding the turn is
  picked by `current // availability_lead % len(variants)` from the variants that
  have something to do this epoch, and holds the turn for `availability_lead`
  epochs -- one full commitment round trip, the two epochs a seat needs to seed an
  availability and reveal it. A variant that is ahead now loses at most one round
  trip of dominance instead of every epoch after it, and the variant that fell off
  the roster gets the two epochs it needs to come back.
- **A seat that has been seeded keeps its place in the focus** (`_epoch_focus`):
  the focus is recomputed by every block of the epoch, and a seat whose
  availability the epoch's first blocks mined had nothing left pending, so it
  dropped out of the ranking and a third seat of the same variant took the slot
  the epoch had already paid for -- one variant's seeding soaked up slot after
  slot while the pair it was holding was mined from under it. An already seeded
  seat is now a candidate ahead of a seedable one.
- **The miner signs the reveal before the next availability**
  (`sccp.miner.epoch_pipeline.EpochPipeline.step`): the nonce sequence decides
  which of a seat's transactions a builder sees, because a sender is ranked by its
  queue head. A reveal behind its own availability costs a seat two of the epoch's
  five single-transaction blocks instead of one, so the epoch that hands the turn
  to the other variant lost the incumbent's pair: measured on the six-seat replay,
  four of nine epochs completed one seat and no game. With the reveal at the lower
  nonce the replay completes a matchable pair every epoch after the seeding one,
  and both variants take their turn (`tests/unit/test_chain_mempool.py`).
- A refusal the chain cannot revisit (`WINDOW_REFUSALS`) is remembered and
  reported but no longer abandons the pair's other transaction, so a reveal the
  node refuses as "committed no availability" still leaves the seat's availability
  in the pool in the same tick instead of a chain tick later.
- `tests/unit/test_epoch_pipeline.py`: the step contract is reveal first; the
  running-stack replay posts a seat's reveal ahead of its availability, the same
  order the pipeline signs them in, and asserts both variants complete a pair.

## [0.80.11] - 2026-12-28

A PGN comment was a notes field on a public ledger. `chess.pgn` parses `{...}`
and `;` comments, `!`/`?` glyphs, `$1` numeric glyphs and variations, and
silently drops a token it cannot read -- `1. e4 hello e5` replays as `1. e4 e5`
-- while `game_hash` covers only the moves and the result. The
canonical-transcript rule from 0.80.10 made a proof carry one exact render, but
the grammar still accepted the text: `sccp verify pgn` took a commented PGN, and
anything that parsed a PGN outside the proof builder kept it.

The grammar has no such text now. `validate_pgn` refuses comments, annotations,
variations, `%` escape lines and stray tokens before a PGN can become a game, a
proof or a block, offline as well as on chain; the canonical render stays as the
second belt for header order and whitespace.

### Changed

- **PGN comments, annotations and variations are refused**
  (`src/sccp/chess/pgn.py`): `_require_plain_pgn` requires the movetext to be
  exactly the transcript the parsed game replays to, in canonical SAN, with its
  move numbers as the only other tokens.
  - Comments: `{ ... }`, an unterminated `{`, `;` to end of line, and a `%`
    escape line (skipped entirely by the parser) raise `PgnValidationError`.
  - Annotations: `$n` numeric glyphs and the `!`/`?` glyphs.
  - Variations: `( ... )`, which the offline verifier used to accept and ignore
    for hashing.
  - Stray tokens: anything `chess.pgn` would have dropped, e.g. `1. e4 hello e5`.
    A move number glued to its move (`1.e4`) is still accepted; canonical SAN is
    required, so a missing check or mate marker is a different token.
- `validate_pgn` runs the text check after the replay and the outcome check, so a
  game that cannot be replayed still reports its replay error first. Its recorded
  complexity is 27 (was 28: the proof-only variation check it replaces is gone).
- `tests/unit/test_pgn_invalid.py`: a parametrised set of decorations (a comment,
  a clock comment, an unterminated comment, `;`, `$1`, `!`, `??`, stray words, a
  trailing token), an escape-line test, and variations refused offline as well as
  with a certificate.
- `tests/unit/test_transcript.py`, `tests/unit/test_verification.py`,
  `tests/unit/test_tx_budget.py`: a commented transcript is refused by the
  validator (`ProofFailure.PGN`, "comments are not allowed"), while whitespace
  and header order are still refused by the canonical render.
- `tests/unit/test_game_hash.py`: the hash test covers headers only; a commented
  PGN no longer parses to a hash at all.
- `docs/design/PROTOCOL.md` 2.5, 3.2, 3.4 ("A PGN is its transcript") and 12.5;
  `docs/design/CAPACITY.md` 3; `docs/design/WHITEPAPER.md` 8.3.

## [0.80.10] - 2026-12-28

A proof could be padded past the block it had to fit in. `game_hash` covers the
moves and the result, not the text, so a comment block, an annotation or a
reordered header could grow a transcript from 785 bytes to the full
`max_pgn_bytes` of 262,144 under an unchanged hash -- and the miner selects its
quota of the largest pending proofs without a size check. Ten such proofs needed
2,934,368 bytes of a 1,048,576-byte block, which is not a limit but a height
nobody can build, and it took no special effort to reach: `max_pgn_bytes` was 26
times the longest transcript a legal game can hold (a 400-ply PGN is under 3,300
bytes), so the cap was only ever reachable by padding.

Three things close it, one at each layer the padding touched. A proof's PGN must
now be the canonical transcript, byte for byte; the cap is back to the size of
real games; and no parameter set may ship whose quota does not fit its block.

### Fixed

- **`build_win_proof` refuses a transcript that is not the canonical render**
  (`src/sccp/protocol/transcript.py`): a PGN whose text differs from
  `render_transcript_pgn(certificate, final_position, result)` raises
  `TranscriptError`, so a miner cannot build a proof its own block will refuse.
  Comments are still valid in an offline PGN (`sccp verify pgn`) and in stored
  transcripts -- they are not block data.
- **`verify_win_proof` re-renders and compares**
  (`src/sccp/protocol/verification.py`): a proof whose PGN is padded, reformatted
  or annotated now fails `ProofFailure.PGN` instead of being hashed and admitted.
  The check runs after the replay, so a game that does not replay still reports
  the replay failure first.
- `tests/unit/test_transcript.py`: a padded PGN is refused at build time.
- `tests/unit/test_verification.py`: a padded, a reformatted and an annotated
  transcript each fail with `ProofFailure.PGN`, and the same proof with the
  canonical render still verifies.

### Changed

- **`max_pgn_bytes` 262,144 → 16,384 on every network** (`src/sccp/config.py`):
  five times the longest transcript `max_plies` allows, so the cap is again a cap
  on games rather than on padding. `PROTOCOL.md` 12.5 and `CAPACITY.md` 3 record
  the new partition.
- **`_check_invariants` rejects a parameter set whose quota cannot fit a block**:
  `k_max * (max_pgn_bytes + PROOF_ENVELOPE_BYTES) + BLOCK_ENVELOPE_BYTES <=
  max_block_bytes`. The constants are derived, not chosen:
  `PROOF_ENVELOPE_BYTES` is 4 × 2 × `HYBRID_SIGNATURE_SIZE` hex-encoded plus 4,096
  for the certificate (31,088 B, measured at 28,822 B on the devnet fixture) and
  `BLOCK_ENVELOPE_BYTES` is a sealed header and bare coinbase, measured at 995 B
  and budgeted at 2,048 B. Mainnet's quota of ten largest proofs is 474,720 B --
  476,768 B with the block envelope budgeted, 45.5% of a block.
- `tests/unit/test_config.py`: a cap the quota cannot carry is rejected, and every
  shipped `NETWORKS` entry fits its own quota of largest proofs.
- `tests/unit/test_tx_budget.py`: measures the proof envelope, asserts the quota
  arithmetic for the shipped networks, and asserts a padded proof is refused.
- `docs/design/PROTOCOL.md`: new 3.4, "A proof's transcript is canonical", and
  12.5's cap table and size-budget prose. `docs/design/CAPACITY.md` 3 no longer
  names `max_pgn_bytes` as the parameter to revisit: it is bound to the quota by
  the invariant.

### Operational

- **`rules_hash` moved, so the genesis documents were regenerated and every
  network's pin moved:** testnet
  `5bffd6fbd1b76f477de06aef03812890feec271e61ab139e89feebe7003f6839`, mainnet
  `790f850ddd39ef0e509837288a25492453826d65e0f387f9a79ba5bb4c71876b`, devnet
  `e07ad40f8ef7d2031b6ef590f99a4e2f3edce5afd47660a8a49f4420eda37e06`.
  `scripts/make_genesis.py --check` passes, and the `NetworkParams` pins agree
  with `genesis/*.json`.
- A fresh devnet or testnet chain needs no flag: both rules hold from height 0,
  because they are rules rather than activations. A running chain would need its
  coordinated upgrade before this change (mainnet is pre-genesis).
- No miner, relay or wallet change is needed to produce a valid proof: every
  honest producer already renders through the helper that now defines the
  canonical text. What changed is that a padded transcript no longer earns
  anything.

## [0.80.9] - 2026-12-28

0.80.8 deployed and the testnet still let settled wins expire: the pending pool
climbed past thirty proofs while the node mined heartbeats, one proofless block
at a time. Body ordering and pool admission were not the last of it. The
settlement miner tries every pending proof's winner by address and stops at the
first block it adopts, and a winner whose only pending proof is a custom token's
can build nothing but a heartbeat -- always buildable, because the pool holds a
transaction. A Chess960 seat whose address sorts between the two standard ones
took every poll it was offered, so the standard seat whose own node stopped
sealing had none of its wins settled after that (22 pending at height 164, the
oldest due to expire at 177) while the seat that sorts first settled 17 of 17.

### Fixed

- **A token-only winner in the candidate list pre-empted every weighed block
  (`node/miner.py`).** `NodeMiner._candidates` sorted the pending proofs' winners
  by address alone, and `mine_once` returns on the first block the node adopts,
  so a candidate with no weighed proof of its own -- a custom token's win rides
  as an unweighed extra and never fills the quota -- built its heartbeat and ended
  the poll. Candidates are now ordered by how many settleable weighed proofs they
  have, highest first, with the address order and the node's own address (the
  heartbeat fallback) unchanged behind them
  (`tests/unit/test_registered_token.py::test_a_token_seat_never_pre_empts_the_weighed_block_a_pool_can_fill`).
- `tests/unit/test_registered_token.py`'s two-variant staging is now
  `_staged_variant_proofs`, which the new test seeds with token seats that sort
  below the standard ones -- the order that used to starve them.

## [0.80.8] - 2026-12-28

0.80.7 deployed and the testnet stopped settling proofs: the chain grew by
heartbeats, a proofless block at a time, while every finished game's proof sat in
the pool. Both ends of the pool/block line were wrong, in opposite directions --
the node refused proofs its own miner would have built a valid body from, and
built bodies its own `connect_block` refused. A weighed proof and a custom-token
extra were selected separately and concatenated, so the body ignored the
`proof_id` order validation demands; and admission applied the block rule that a
body's proofs need distinct opponents across the whole pool, which on a two-seat
roster is a pool that takes one proof per seat and then nothing. Ordering now
happens in the builder (`block_builder.ordered_proofs`) and distinct opponents at
selection (`Mempool.select_proofs`, `Mempool.select_extras`), which is where both
rules were always meant to live.

### Fixed

- **The sealer's body carried its proofs out of `proof_id` order
  (`miner/block_builder.py`).** `BlockBuilder.build` took the weighed quota and
  the custom-token extras as two selections and concatenated them, and
  `_check_body` refuses any body whose proofs are not sorted by `proof_id`. On
  the 2026-12-27 testnet every body built for the node's settlement miner (a
  standard seat) held one standard win and one Chess960 extra whose id sorted
  first: `connect_block` refused it, the miner fell through its candidate list to
  a Chess960 seat that could only build a *heartbeat* -- proofless, one
  transaction, no subsidy -- and its own mempool refused the standard proofs it
  might have used instead (next item). The chain advanced, nothing settled, and
  every finished match's proof stayed pending. Bodies are now assembled through
  `ordered_proofs`, which sorts across the groups
  (`tests/unit/test_block_builder.py::test_a_body_carries_its_proofs_in_proof_id_order`).
- **A pool that held proofs refused the next proof against any seat already named
  as a loser (`chain/mempool.py`).** Admission passed the losers of the other
  *pending* proofs to `check_proof`, which enforces the block rule that a body's
  proofs need distinct opponents. Pending proofs land in different blocks, so that
  was never the pool's rule, and on a two-seat standard roster one seat is always
  the loser: after one pending proof per seat the node answered every further
  proof with `opponent ... appears twice in one block` (four admitted, the epoch 6
  and later games all refused). Admission now passes no opponents, and the rule is
  enforced where it belongs -- `Mempool.select_proofs` and
  `Mempool.select_extras(..., opponents=...)` keep one body to one proof per
  opponent (`tests/unit/test_chain_mempool.py::test_two_proofs_against_one_loser_both_wait_in_the_pool`
  pins the pool's answer and `select_extras`'s skip).
- `tests/unit/test_registered_token.py::test_a_token_proof_rides_as_an_extra_beside_a_weighed_proof`
  now asserts the built body is in `proof_id` order and that an extra against a
  seat the quota already beat is skipped.
- **The explorer's ZQWX row read "0 ZQWX" as its block reward
  (`src/web/src/lib/assets.ts`).** 0.80.7 removed `variants` from
  `GET /v1/params`, and the explorer still built its token rows from that list:
  with none it fell back to the pre-load placeholder, whose `subsidy` is 0, so the
  Tokens table's BLOCK REWARD column showed `0 ZQWX` while the "Block reward"
  stat card above it read the document's real 50 ZQWX -- and the same row would
  have hidden a halving or a supply cap. The native row is now
  `nativeTokenFor(params)`, projected from the document's own issuance fields
  (`subsidy`, `halving_interval`, `max_supply`, `min_plies`,
  `standard_time_control_*`), with an older node's `variants` list still
  honoured when it is present; C960 and every other token keep arriving from
  `GET /v1/tokens`. `src/web/src/lib/assets.test.ts` pins the no-`variants` case
  and the halving/cap arithmetic.

### Operational

- No consensus rule, parameter, genesis document or CLI changed: `rules_hash` and
  the network pins are the ones 0.80.7 set, so a running chain needs no upgrade
  step beyond the new build. The pool-side fix is what an existing node needs a
  restart for -- its pending queue still holds only the proofs the old admission
  let in.
- The explorer fix is a bundle rebuild with no node restart: `deploy-explorer`
  triggers on `src/web/**` and switches the symlink, so a push of this fix to
  `main` redeploys the UI on its own.

## [0.80.7] - 2026-12-27

A token registration costs one transaction's fee, and everything after it is the
registrant's rules: the ruleset (`register_token` names any existing python-chess
variant), `min_plies`, the start position and the time control. Nothing stopped a
registrant naming a position that is mate in one for the side to move and a
one-ply floor, and every proof such a token then produced counted like any other.
It filled the block's proof quota, so it earned the `k * WIN_UNIT` chess term of
chain work; it was what the header's `proofs_settled` reported, so it was what the
proof-count retarget read; and every one of its wins went into
`miner_stats.wins`, which is the weight a seat carries at a finality checkpoint.
One cheap registration bought blocks, difficulty and a two-thirds quorum for every
other variant and for ZQWX.

The rule now is that a custom token mints itself and nothing else. There are two
kinds of token and no third: native **ZQWX**, which is standard chess -- the
trusted game, the asset the block subsidy is paid in, and the only thing a block's
quota is filled from -- and **custom tokens**, every other variant, C960 included.
A custom token is never a consensus parameter: its record is consensus state,
registered at genesis or by a transaction. Its proofs are *unweighed extras*: they
settle a game, credit the winner and mint the token, and buy nothing ZQWX buys --
no quota slot, no chain work, no proof-count retarget, no finality weight -- and
its time-forfeit witnesses are paid out of the token rather than out of ZQWX. A
sealer that carries a stranger's token proof is paid a settlement share of that
token's mint for it, so token play is permissionless on both sides: a token's
player needs no ZQWX miner of its own, and a sealer needs no token of its own. No
rule inspects a token's material balance, opening or ply floor: an unbalanced
position stays registrable, and its games stay valid proofs *of that token*. What
changed is what they buy.

### Changed

- **A proof is weighed only when it is a standard-chess win by the sealer
  (`chain/block.py: weighed_proofs`, replacing `qualifying_proofs`).** One
  predicate answers the quota, the chain work and `proofs_settled`, and it no
  longer asks the state anything: `proof.variant == "standard" and
  proof.winner == header.miner`. `_check_proof_count` demands `weighed == required`
  with `len(proofs) - weighed <= required`, so a custom token's proofs may ride
  beside a full quota but can never be the quota, and none ride while the quota is
  zero. A standard proof won by anyone else is refused outright (`check_proof`), so
  an extra is always a custom token's.
- **`proofs_settled` commits the weighed count (`protocol/models.py`,
  `chain/block.py`).** The header already carried the field for the proof-count
  retarget; it now records `weighed_proofs` rather than `len(block.proofs)`, and
  the validator checks it against that. A light client needs no change --
  `light/headers.py` already appends `header.proofs_settled` to its window -- so an
  extra token proof can neither move the retarget nor mask a starved roster's
  window.
- **Chain work is credited for weighed proofs only
  (`chain/difficulty.py: earned_block_work`).** The parameter is the weighed count,
  so the chess term is earned by standard-chess wins alone and a branch that pads
  itself with a rigged token's proofs cannot outrun a branch of equal length that
  carries real ones.
- **`MinerStats.token_wins` keeps a custom-token win out of finality weight
  (`chain/state.py`, `chain/finality.py`, `chain/block.py`, `chain/timeout.py`).**
  `_apply_proof` counts every settled win in `wins` -- one number per miner for the
  ledger -- and every non-standard win in `token_wins`;
  `eligible_weights` weighs `max(finality_min_weight, wins - token_wins)`;
  equivocation (`finality.apply_equivocation`) and a witness slash
  (`timeout.apply_slash`) reset both counters, so a burned seat stays burned. The
  counter round-trips through the state root and the snapshot, and a snapshot
  written before this build loads with `token_wins = 0`.
- **A custom token's mint is divided by a rule that never asks whose proof it is
  (`chain/block.py: token_reward_payouts`, `settle_block_rewards`,
  `apply_block_rewards`).** The variant's scheduled subsidy is minted once per
  variant per block as before; `BlockRewards` now carries `token_payouts` (sealer
  and winners, matured like coinbase) and `token_witness_payouts` (spendable), and
  the split is: the time-forfeit witness slice in the token, then
  `token_settlement_share_bps` to the sealer, then equal shares across that
  variant's proofs, remainder to the lowest `proof_id`. A sealer that won every
  proof of the variant still receives the whole mint, and the shares sum to the
  minted amount to the unit, so `minted_assets` stays equal to the coinbase's
  `variant_rewards`.
- **A custom token's time-forfeit pays its witnesses in the token
  (`chain/block.py: witness_forfeit_payouts`, `_forfeit_witnesses`).** The native
  slice now funds standard-chess forfeits only -- it is a share of the native
  subsidy -- and a token's forfeit pays the same share of that token's own mint to
  the same eligible witnesses. `witness_forfeit_payouts` no longer takes `height`.
- **The mempool splits weighed proofs from extras, and sizes the extras
  (`chain/mempool.py: select_proofs`, `select_extras`; `miner/block_builder.py`).**
  `select_proofs` returns the sealer's own standard proofs. `select_extras`
  returns any winner's custom-token proofs against the room the quota leaves in the
  block (`max_bytes`), so a stranger's 256 KiB PGN is passed over rather than
  oversizing the block.

### Added

- **`NetworkParams.token_settlement_share_bps` (`config.py`, 1 000 bps).** The
  sealer's cut of a custom token's block mint, off the top. It is a network
  parameter, like the clock standard chess is played under -- never a per-token
  setting.
- **`NetworkParams.standard_time_control_initial_ms` /
  `standard_time_control_increment_ms` / `standard_time_control_delay_ms` and
  `standard_variant` (`config.py`).** Standard chess's clock as three explicit
  fields, with the variant built from the network's own schedule for `variant()`,
  `variant_names()` and `variant_for_asset()`.

### Removed

- `NetworkParams.variants` (the variant list a network could declare) and
  `State.is_network_variant`: standard chess is the one variant a network
  declares, and every other variant is consensus state.
- `NetworkParams.token_isolation_height` and `token_isolation_active(height)`: the
  rule holds at every height because it is the rule, not an activation.
- `qualifying_proofs`, and the `network_variants` filter on
  `Mempool.select_proofs`.

### Tests

- `tests/unit/test_registered_token.py` (9 cases):
  `test_a_token_proof_never_fills_the_quota` -- the registration settles in a
  heartbeat block and the proof stays pending as an extra, with the weighed count
  zero whoever won it; `test_a_block_of_token_proofs_alone_is_refused` -- the same
  body with the proof in it fails the quota check ("0 weighed");
  `test_a_token_proof_rides_as_an_extra_beside_a_weighed_proof` -- an end-to-end
  block carrying one weighed standard win and one stranger's token proof, asserting
  the header counts one, the mint splits between sealer and winner, and the
  winner's win carries no finality weight.
- `tests/unit/test_chain_block.py::test_token_reward_payouts_split_the_mint_between_sealer_and_winners`
  -- the split, the self-mined case, the remainder, and a token forfeit paying its
  witnesses in the token.
- `tests/unit/test_chain_finality.py::test_a_token_win_carries_no_finality_weight`
  -- `wins` 9 with `token_wins` 9 weighs nothing; a network win still weighs 9.
- `tests/unit/test_chain_mempool.py`: a standard proof is never an extra;
  `tests/unit/test_chess960.py`, `test_config.py`, `test_chain_state.py`,
  `test_epoch_follower.py`, `test_gameplay.py`, `test_pgn_valid.py`,
  `test_verification.py` and `test_clocks.py` follow the collapsed model.

### Documentation

- `PROTOCOL.md` 12.2 now says "Only weighed proofs fill the quota" and sets out
  who a custom token pays (witness slice, sealer share, winners); the header table
  describes `proofs_settled` as the weighed count and `miner` as the required
  winner of a weighed proof; 10.3 (the coinbase's `variant_rewards` and the split),
  10.4 point 5 (a token's witnesses are paid in the token), 10.2 (C960 is a custom
  token with no privilege), 12.1 (earned work), 12.6 (finality weight) and 14.7
  (light-client replay) say the same. `WHITEPAPER.md` 11.7, 12.4, 13.6, 14.5, 14.6
  and 16.5 follow; `THREAT_MODEL.md` rewrites the attack row and its tests;
  `BIG_PICTURE.md` 3.1 and `MAINNET_BLOCKERS.md` 4.1 are updated, and
  `ONBOARDING.md` 3 and 8 say the proof-count retarget reads the weighed count and
  list `token_settlement_share_bps` among the parameters.
- `tests/architecture/test_size_budgets.py`: `chain/state.py` 1 932 lines,
  `chain/block.py` 1 682 lines and `State` 48 methods, each with the reason in the
  comment -- a new consensus rule in a validation module is not drift.

### Operational

- **`rules_hash` moved, so the genesis documents were regenerated and every
  network's pin moved:** devnet
  `4345031a8872e536e9ea959249b3d65b88a3fa7579d893b1a4cf50496498dc31`, mainnet
  `0908ac957b87fda75d868e3c22c52eb460867b49b32278c7e234bb7883e036c9`, testnet
  `7ed4bdab46b4dda55ec97acb39584210920d3cf550b42e1fd5989f63d2912347`.
  `scripts/make_genesis.py --check` passes, and the `NetworkParams` pins in
  `config.py` agree with `genesis/*.json`.
- A fresh devnet or testnet chain needs no flag: the rule holds from height 0,
  because it is the rule rather than an activation. A running chain would need its
  coordinated upgrade before this change (mainnet is pre-genesis).
- No CLI, relay or wallet change is needed: a token's games are settled, its asset
  minted and its proofs submitted exactly as before. What changed is what they
  buy, and that any miner who filled the quota may carry a token's proof.

## [0.80.6] - 2026-12-27

`sccp-testnet-1` stopped answering its players. The relay's log for the minute
before it went quiet held 13 366 answers of `404` on `GET /v1/matches/<id>`, for
1 859 different ids: 6 610 from `witness-3` and 6 756 from `miner-1`, both
processes asking about the same set, each id exactly four times a minute per
process. Nothing was wrong with the relay. It keeps only 64 closed sessions
(`CLOSED_SESSION_HISTORY`), and both pollers kept every id they had ever seen:
once a match left the open list they followed it up on every poll, and a 404 was
stepped over without ever being treated as final, so a forgotten session was
asked about for ever. The node had a second, quieter storm of the same shape —
`POST /v1/proofs` answering 400 to the same proofs over and over — because a
proof refused for any reason other than "already holds it" or "past its claim
window" was re-announced on every chain interval, five seconds apart, with no
backoff and no record of the refusal.

Both loops are now finite. A 404 is final: the miner refuses the match, the
witness closes it, and neither asks again. A failure that is *not* a 404 keeps
the match ours — it is recorded once and retried, after a wait that doubles from
five seconds to five minutes in the miner. A refused proof stays queued — its
epoch still has to close, and only proofs close epochs — while the wait between
attempts doubles and the node's refusal is reported once instead of silently
every five seconds.

### Fixed

- **A pruned session is followed up once, not for ever
  (`miner/engine_miner.py`, `witness/service.py`).** A miner that already knows a
  match follows it up by id once the relay's filtered listing no longer shows it,
  because that is how the last game of an epoch gets its result co-signed and its
  timeout claim built. Both sides treated every error from that follow-up the
  same way, so an id the relay had pruned came back on the next poll, and the
  next: 13 366 requests a minute for 1 859 pruned ids, on a guest that has 7.9 GB
  and was using 1.6. The witness now closes the entry on a 404 and the miner marks
  it refused, which is the difference between a match that has ended and a match
  the relay could not answer for. Anything else — a timeout, a 5xx — is retried
  after `FOLLOW_UP_BACKOFF_SECONDS`, doubling to `FOLLOW_UP_MAX_BACKOFF_SECONDS`,
  and refused once when it first happens.
- **A proof the node keeps refusing is backed off, not re-POSTed
  (`miner/engine_miner.py`).** `_announce_proof` only dropped a queued proof when
  the node's message contained "claim window" or "already", which is right for
  finality and wrong for everything else: an early proof whose settlement height
  the chain had not reached was announced again on every chain tick for as long as
  it stayed early, and nothing was logged, so the only trace was the node
  answering 400. Now the first `PROOF_RETRY_ATTEMPTS` refusals are retried at the
  chain cadence as before, the last of them is recorded once, and the wait
  between attempts doubles from the chain interval up to
  `PROOF_RETRY_MAX_BACKOFF_SECONDS`. The proof stays queued throughout: dropping
  it would leave the epoch it belongs to unable to close.
- **A reveal the chain has no availability for is asked about once, not every
  chain tick (`miner/epoch_pipeline.py`).** `miner-1` was re-registered in the
  middle of an epoch it had never committed availability for, so every reveal it
  built for that epoch was refused with `committed no availability for epoch N` —
  and the pipeline rebuilt and re-POSTed the same reveal on its next step, five
  seconds later, for the rest of the epoch: 400s in the node's log and a refusal
  line in the miner's. The answer cannot change inside the window. Availability
  for epoch `E` has to be mined in a block of epoch `E - availability_lead` or
  earlier (and the network refuses a lead below two), and this pipeline reveals
  `epoch + 1`, so every block that could still carry that commitment is already
  mined when the question is asked. That refusal — and the other duplicates and
  nonce mismatches in `WINDOW_REFUSALS` — now raises once and the `(kind, epoch)`
  pair is dropped until the chain moves on; anything else, a nonce the node is
  still carrying or a fee to fix, is still retried on the next tick.
- **A 404 from the relay is its own error (`errors.py`, `miner/clients.py`).**
  `RelayNotFound` is raised on the first 404 answer, before any retry, and
  `is_gone()` recognises it by type — the old string test on the message is kept
  for relay clients of a miner's own that raise a plain `RelayError`, so their
  behaviour does not change.
- **A join for a seat the relay holds no key for is a 400, not a 500
  (`miner/matchmaker.py`).** Both the join and the result signature indexed the
  relay's public-key map directly, so a session naming an address outside the
  registry raised `KeyError` and the API answered 500 — logged by the drip on
  2026-12-27 while the guest was under stress. Both lookups are now guarded and
  refuse the request by name.
- **A witness poll bug can no longer leave a witness that signs nothing
  (`cli/witness.py`).** The poll thread let an exception end it, which left the
  HTTP API up, `/v1/status` answering, and nothing ever signed again. The thread
  now logs the failure and keeps polling. The interval moved into the same loop:
  the first poll used to run *before* uvicorn bound the port, so a slow or failing
  round kept the API unopened — a healthcheck reading `connection refused` — and
  a first poll that raised took the process down before it ever listened. The
  node's `/v1/tokens` read moved with it: a node replaying `chain.sqlite` cannot
  answer that either, so it is retried every 30 s rather than ending the witness,
  which is still a witness for standard chess in the meantime.
- **Every container is capped in memory and processes
  (`docker-compose.yml`).** Fourteen services shared an `e2-standard-2` with 8 GB
  and nothing in the file capped one of them, so a service in a loop could grow
  until the guest thrashed, and the kernel's OOM killer picks the largest process
  on the box — here, the node. `mem_limit`/`pids_limit` now sit on the
  `x-sccp-service` anchor (512m/128) with larger caps where the work is: the node
  3g/512, the relay 1g/256, `autoheal` 128m/64. They are backstops above what a
  healthy stack uses — a Stockfish seat needs 256 MiB — not reservations, and
  `tests/unit/test_deploy_compose.py` fails if a service leaves the anchor or is
  capped below that.
- **A witness reports each refusal once and stops at 200 (`witness/service.py`).**
  Refusals were appended per poll with no bound and no de-duplication, so a
  witness that had followed up 1 859 ids serialised 1 859 refusal strings on every
  `/v1/status` read. Identical reasons are now recorded once, and the list is
  capped at `MAX_REFUSALS`.

### Removed

- **The two extra role miners — the deliberately slow seat and the GNU Chess
  seat — are gone.** They were children of the `traffic` container, priced by a
  host budget, and the first deploy of the new compose file stopped on them: the
  budget reads `/proc/meminfo` capped by the container's own cgroup limit
  (`available_memory_mb`), the traffic container had just been given
  `mem_limit: 1g`, and `RESERVED_MEMORY_MB` is 1024, so
  `(1024 - 1024) // 256` left room for 0 of the 2 seats. Rather than size a cap
  around arithmetic that only ever described the bare VM, both seats are removed:
  the roster is the four Compose miners (two standard, two Chess960).
- **What went with them.** `deploy/synthetic_miner_creation.py` (the pool, the
  `sccp miner run` children, the capacity check and the seat report) and its
  unit tests; the traffic generator's `--extra-miners`, `--max-extra-online`,
  `--extra-miner-churn`, `--no-extra-miner-churn`, `--witness-key-file`,
  `--witness-url` and `--relay` flags, its `extras` plumbing and the
  `| miners:` segment of its cycle line; the bootstrap's `--seat-count` and the
  block-1 seat funding; the stack checker's `--fleet`, `--fleet-only`,
  `--expect-seats`, `--expect-roles` and `--progress-seconds` flags and every
  `fleet_*` helper; the deploy workflow's "Verify the two extra seats" step; the
  traffic container's witness flags, its wait on `witness-2`/`witness-3` and its
  own `mem_limit`/`pids_limit` (back on the anchor, since it no longer runs miner
  children); and `gnuchess` from the
  image. There is no `/stack/synthetic-fleet.json` and no `/data/synthetic-miners`
  any more. The stack check inside the node container is the deploy's only gate
  again.
- **The stack's miners no longer resign at 60 plies.** All four fixed seats ran
  with `--resign-after-plies 60`: on its own turn the side to move resigned once
  a game reached sixty plies, both seats co-signed a `resignation` result and the
  winner proved it, so an epoch was never left without a decisive result. That
  also decided every game the same way — white moves on even ply counts, so sixty
  plies is reached on white's turn and white resigned first, which is why a fresh
  deploy's `GET /v1/matches` read `0-1` across the board. The flag is gone from
  the four miner services: the seats play to completion, so a session ends on
  checkmate, a rules draw (stalemate, insufficient material, the seventy-five-move
  rule, fivefold repetition), a flag, or the network's 300-ply ceiling (which the
  relay will not play past: the match sits until the side to move's clock runs
  out and is finished as a `time_forfeit`), and a deployed run reports how often
  two engines at `--nodes-per-move 5000` actually win. A draw still yields no
  proof, so an epoch of drawn games settles nothing; `--resign-after-plies N` on
  `sccp miner run` remains (off by default) for an operator who wants a proof per
  epoch, and the devnet harness keeps its own 60-ply policy because two seeded
  mock engines can shuffle past the ceiling.
- **The timeout path no longer runs on live evidence.** The slow seat is what
  made a 10+0 clock really run out inside the deployed stack. Timeouts stay
  covered by the protocol tests; a flag on the live testnet now means a seat was
  wedged or starved.

## [0.80.5] - 2026-12-24

Testnet was settling games nobody had played. Every decisive proof is held to
its variant's `min_plies`, but a `time_forfeit` was exempt: a clock could run out
before the floor and the flag still settled, so a stalled clock became the
cheapest win on the chain. The live chain said so — of the two hundred most
recent proofs (epochs 1216–1330) 170 were `time_forfeit`, 137 of them below the
floor, the most common length three plies, against one checkmate. The exemption
is gone, testnet plays a full fifteen moves a side (30 plies), and the relay no
longer awards a flag below the floor. The mempool's roster selection was broken
in the same window: an epoch's five slots went to five seats' availabilities and
completed no seat, or completed a standard seat and a Chess960 seat that the
pairing rule cannot match, so the next roster came back empty or unpairable, no
game opened, and no proof was won to return the capacity that would have let the
following seat finish.

The floor alone would have settled nothing, because the clocks were running out
on latency rather than on chess. Fifty-eight finished sessions were replayed
from the relay's own receipts: not one could have reached the floor (shortest
game 2 plies, median 10, longest 25) and the slower seat was spending 84, 70,
140 and 189 seconds on its own moves. The miner was making the node's costliest
read on every relay poll — `GET /v1/finality` measured at 1.9 s a call, 8.7 s at
its worst, against 0.11–0.23 s for every other read a tick makes. The walk
itself was already memoised and re-verifying a six-signer set costs 1.2 ms; what
the read cost was a wait, because it took the node's write lock to fetch one
dict entry and a block ingest holds that lock for seconds. Six miners at two
polls each queued behind every block, and the queue that built up was charged to
a sudden-death clock by seats that had only been waiting for their turn. The
miner's node bookkeeping now runs on its own cadence, the read answers without
the lock, and the floor is fifteen moves a side rather than twenty, so the
sudden-death ten minutes the rest of the fleet expects clears it: the deliberate
36 s-a-move seat (`deploy/synthetic_miner_creation.py`) flags after sixteen of
its own moves, at ply 32. Twenty minutes a side was tried first and is not what
this ships — see below for what a block's ingest turned out to be spending the
lock on, which is the bigger half of the same problem.

### Fixed

- **A block's ingest spends its write lock on less (`chain/block.py`,
  `chain/state.py`, `chain/timeout_record.py`, `chain/storage.py`,
  `node/service.py`).** The deployed chain was replayed block by block on
  2026-12-24 to find what a block costs, and the answer was not validation: at
  height 1,600 `State.copy()` was 132 ms of a 139 ms copy — `deepcopy` of
  1,411 timeout claims at 118 ms and 257 epoch records at 14 ms — and the pool's
  projection pays that copy a second time per block; every block also re-verified
  its epoch's drand beacon with a BLS12-381 pairing in pure Python, 235 ms on a
  fast laptop, once per proof on top of the boundary block's own attestation.
  Both are gone: a claim record is cloned shallowly (the lifecycle fields a
  dispute writes are the record's own, the frozen protocol models are shared,
  and `State.copy` already shared those for matches and proofs) and so is an
  epoch record (only `ended_at_height` is ever written), and the proof checklist
  is handed the memoised verifier `_quicknet_signature` that the header path
  already used, so a round is paired once however many proofs and blocks cite
  it. A block this node already holds and already wrote is now answered without
  being persisted, re-based or indexed again: six miners on one height is six
  deliveries of the same block, and `add_block` was already a no-op for a hash
  it knew — the duplicate was the most expensive way to learn nothing changed.
  The guard asks the store (`Storage.has_block`) and not just the chain, because
  a block connected from the orphan pool was never persisted itself and still
  has that write owing. Pinned by
  `tests/unit/test_api.py::test_a_duplicate_block_is_answered_without_writing_or_re_basing_again`,
  `tests/unit/test_api.py::test_a_block_that_was_connected_but_never_written_is_still_written`,
  `tests/unit/test_chain_block.py::test_a_proof_reuses_the_drand_verification_its_epoch_already_paid_for`,
  `tests/unit/test_chain_state.py::test_a_copied_epoch_owns_its_end_height_and_shares_its_sealed_tables`
  and
  `tests/unit/test_chain_timeout.py::test_a_copied_claim_owns_its_lifecycle_and_shares_its_signed_payload`.
- **A flag below the proof floor is a no-show, not a win (`chess/pgn.py`,
  `miner/matchmaker.py`).** `validate_pgn(require_win=True)` refuses a decisive
  game below the variant's `min_plies` whatever ended it, `time_forfeit`
  included, and `Matchmaker._flag_locked` abandons a session whose clock runs out
  before the variant's `min_plies` instead of signing a flag receipt for it, so
  the stalling seat is charged a no-show and no chain is asked to settle a proof
  it would refuse. Pinned by
  `tests/unit/test_pgn_valid.py::test_time_forfeit_is_negotiated_by_clock_evidence`,
  `tests/unit/test_clocks.py::test_low_ply_forfeits_are_no_longer_provable` and
  `tests/unit/test_relay_timed.py::test_a_flag_below_the_proof_floor_is_abandoned_not_won`.
- **An epoch's slots are spent on one pairable pair (`chain/mempool.py`).**
  `_epoch_focus` chooses the two seats of one variant that can reach the next
  roster most cheaply — finishable seats first, then seedable ones, then the
  cheaper pair, then an epoch-rotated turn — preferring a variant that can
  complete a pair this epoch and otherwise the one it can seed for the next.
  Everything outside that focus waits, so the epoch cannot spend its slots on
  halves the pairing rule then refuses, and two nodes with the same pool still
  build the same body. Over thirty simulated epochs of the live stack the
  concentrated layouts — every seat standard, or three seats of each variant —
  go from 17 and 18 of 30 pairable epochs (longest drought 3 and 2) to 29 of 30
  in every layout, the one miss being the epoch that can only seed. Pinned by
  `tests/unit/test_chain_mempool.py::test_every_epoch_of_a_running_stack_completes_a_pair`
  and `tests/unit/test_chain_mempool.py::test_every_epoch_of_a_running_stack_completes_one_variant`.
- **The browser refuses a sub-floor game (`web/src/lib/proof.ts`,
  `web/src/lib/verify.ts`).** `buildWinProof` now raises `ProofBuildError` when
  `result.plies < params.min_plies`, as `validate_pgn` would, instead of wrapping
  a proof the node is certain to turn away, and `verifyProof`'s low-ply rule
  fails a proof below the floor even when `low_ply` is declared truthfully — a
  truthful low ply is no longer a passing row. Pinned by
  `src/web/src/lib/proof.test.ts` (`refuses a game shorter than the network's
  proof floor` and `refuses a proof below the network's floor even with a
  truthful low_ply`).
- **The miner's node reads no longer set the pace of its relay poll
  (`miner/engine_miner.py`, `cli/miner.py`).** A tick is a relay read in about
  0.1 s, but `_attest_finality` asked the node for its epoch-boundary checkpoint
  on every one of them, and `GET /v1/finality` was measured on the deployed
  testnet node at 1.9 s a call (8.7 s at its worst) — twelve concurrent walks a
  second from one stack's six miners. The saturating node then charged its queue
  to whichever seat was to move, which is why the clocks ran out on moves the
  miner had already chosen. `MinerConfig.finality_interval_seconds` (15 s,
  `--finality-interval-seconds`) now bounds the checkpoint read and
  `MinerConfig.chain_interval_seconds` (5 s, `--chain-interval-seconds`) bounds
  the rest of the node work — the availability/reveal step's `/v1/status` and
  `/v1/accounts`, the re-check of a submitted timeout claim, and the
  re-announcement of a queued win proof, which the miner used to re-POST on every
  poll while the game's own epoch had not yet ended. Both gates take `0` for the
  old per-poll behaviour, a fresh miner is due on its first tick, and a failed
  read is retried at the cadence rather than every half second. Pinned by
  `tests/unit/test_miner_loop.py::test_the_finality_checkpoint_is_read_once_an_interval`,
  `tests/unit/test_miner_loop.py::test_the_chain_step_runs_on_its_own_cadence` and
  `tests/unit/cli/test_miner.py::test_miner_run_passes_the_node_cadence_through`.
- **The finality read no longer queues behind a block (`node/service.py`).**
  `GET /v1/finality` took the node's write lock to fetch the collected
  attestation set — one dict lookup — and `ingest_block` holds that lock for a
  whole block's validation, persistence and side-table reconciliation. Sampled
  against the deployed testnet node on 2026-12-24, the read and
  `GET /v1/matches/{id}`, the other lock-taking read, return within ten
  milliseconds of each other at 2–10 s while the lock-free reads
  (`/v1/games/{hash}/pgn`, `/v1/mempool`, the async `/v1/status`) answer in
  0.2 s: the cost was the wait, not the walk, which `CheckpointWalker` already
  memoises (its `_cached_tip`, `_rosterless` and `_settled` caches are filled by
  a background refresh, and re-verifying a six-signer set costs 1.2 ms measured).
  `_finality_attestations` now holds one signer-sorted tuple per checkpoint,
  published by replacement under the lock, so
  `NodeService._finality_attestations_for` reads a snapshot without it. Pinned
  by
  `tests/unit/test_node_concurrency.py::test_a_finality_read_answers_while_a_block_is_ingesting`
  and
  `tests/unit/test_chain_finality.py::test_a_collected_attestation_set_is_published_not_mutated`.

### Changed

- **Testnet's proof floor is 30 plies and its clock is 10+0 (`config.py`,
  `scripts/make_genesis.py`, `genesis/testnet.json`).** Testnet's standard
  variant and the Chess960 token its genesis registers both run the fifteen-move
  floor, and `c960_token()` defaults to 30 to match: a flagship token with a
  weaker floor than the chain it settles on was the one place a two-move "win"
  still paid. The clock goes back to the sudden-death ten minutes the network
  default and every other network already play — twenty was tried to carry the
  deliberate slow seat over a forty-ply floor, and fifteen moves does not need
  it: `deploy/synthetic_miner_creation.py` spends 36 s a move, so its clock runs
  out after sixteen of its own moves, at ply 32, two plies above the floor.
  `TESTNET_TIME_CONTROL_INITIAL_MS` and the `c960_token()` clock parameter go
  with it, and devnet keeps the 20 plies its fixtures were pinned on and mainnet
  keeps 30 with the 20 its Chess960 token was generated with, so neither rules
  hash moves. Testnet's genesis hash becomes
  `90603ee11e63f7c6105022063ef7b41343f4184720b6f879f4b0e98c8633cd02`. Pinned by
  `tests/unit/test_config.py::test_testnet_requires_fifteen_move_games` and
  `tests/unit/test_config.py::test_testnet_plays_ten_minutes_a_side`.
- **The docs say the floor has no exemption.** `WHITEPAPER.md` 8.4 and 11.6,
  `PROTOCOL.md` 3.2, 8.4 and 10.4, `README.md`, `RUNBOOK.md`,
  `CHAIN_STALLED.md` and `docs/guides/PLAY_AND_EXPORT.md` (with
  `scripts/play_miner.py`) now state that a flag below `min_plies` is a no-show
  rather than a win, that testnet's floor is thirty plies, and that every
  network plays sudden-death ten minutes a side.

### Operational

- The testnet chain restarts from the new genesis document: `token-0960` is
  registered at `min_plies` 30 instead of the 20 the running chain was pinned
  with, so the height-0 state, the rules hash and every hash derived from them
  differ from the chain that is running. Deploy the node, the relay and the web
  bundle together: all three now hold a sub-floor flag to the same rule, and the
  relay reads the clock from the variant the certificate names.
- The miners need no flag to pick up the cadence: `--finality-interval-seconds`
  and `--chain-interval-seconds` default to 15 and 5 in `sccp miner run`, so the
  containers in `docker-compose.yml` behave as before except that they no longer
  query the node's checkpoint twice a second each.

## [0.80.4] - 2026-12-20

Both TLS origins went dark with the instance `RUNNING` and unreachable — SSH, 80,
443 and 8645 timed out while the serial console showed systemd, Docker and every
container healthy — and stayed that way until the instance was reset. The guest's
network had failed exactly as on 2026-11-24: `ens4: Could not set DHCPv4 address:
Connection timed out` at 01:08:34 UTC on 2026-12-21 and `ens4: Failed` at 01:47:40,
and nothing after that.

The watchdog written for the first outage was installed and ticking, and its own
journal is the record of this one: 8,239 runs of the service, one every 65 seconds,
not one gap over 65 seconds in six days, every one of them exiting 0 — and then
none. The last tick started at `00:45:35.36` and finished at `00:45:35.61`; the
guest went on running for another 2,310 s of monotonic time and journald went on
writing, logging `systemd-networkd`'s two `ens4` lines at `+1,180 s` and
`+2,310 s`, and in all of that no further tick was logged, nor any line saying the
watchdog had stopped. The timer was scheduled with `OnUnitActiveSec=60s`: a
relative elapse is state systemd re-derives from the triggered unit's completion,
so the next tick existed only as long as that bookkeeping was kept. Its three
rungs also ran one per tick, which made the only repair that clears a `Failed`
link the third minute of three ticks that never came: on systemd 252
`link_reconfigure_impl()` and `link_carrier_lost_impl()` return early on
`LINK_STATE_FAILED`, so neither `networkctl reconfigure` nor a link flap touches
such a link and only a `systemd-networkd` restart rebuilds it. A watchdog cannot
be allowed to depend on a tick it has not been promised, and a tick has to be able
to finish the job on its own.

### Fixed

- **The minute tick comes from the wall clock, not from the last run
  (`deploy/host/sccp-network-watchdog.timer`).** `OnCalendar=*-*-* *:*:00`
  replaces `OnUnitActiveSec=60s`, so the next elapse exists whatever the previous
  run's unit did. Pinned by
  `tests/unit/test_deploy_network_watchdog.py::test_the_tick_is_kept_by_the_clock_not_by_the_last_run`.
- **One tick walks the whole repair ladder (`deploy/host/network-watchdog.sh`).**
  `networkctl reconfigure`, link down/up and `systemctl restart systemd-networkd`
  all run in the same minute, each followed by the probe, and the tick stops at the
  first rung that works — so the restart is reachable in the minute the link dies
  instead of the third. Pinned by
  `tests/unit/test_deploy_network_watchdog.py::test_a_dead_link_walks_every_rung_in_one_tick`
  and `tests/unit/test_deploy_network_watchdog.py::test_a_link_that_only_comes_back_after_the_restart_recovers_in_that_tick`.
- **The tick no longer queues behind systemd-networkd
  (`deploy/host/sccp-network-watchdog.service`).** `Wants=systemd-networkd.service`
  pulled networkd into the tick's transaction, where `After=` held the tick behind
  networkd's own start job; the ladder restarts networkd itself. `TimeoutStartSec`
  goes to 180s for the longer run and stays below the interval, so a wedged repair
  still cannot hold the next tick. Pinned by
  `tests/unit/test_deploy_network_watchdog.py::test_the_tick_does_not_wait_for_networkd_to_start`.
- **A machine seconds past boot is not an outage (`deploy/host/network-watchdog.sh`).**
  The 90s boot grace used to be the timer's `OnBootSec=90s`, which a calendar tick
  cannot express; the script now ignores an unhealthy link inside the first
  `SCCP_WATCHDOG_BOOT_GRACE` (default 90) seconds of uptime rather than restart a
  DHCP client that is mid-request. Pinned by
  `tests/unit/test_deploy_network_watchdog.py::test_a_machine_seconds_past_boot_is_not_treated_as_an_outage`.
- **The installer restarts the timer (`deploy/host/install-network-watchdog.sh`).**
  `systemctl enable --now` on a running timer is a no-op and it keeps the elapse it
  was armed with, so a changed schedule would have waited for the next reboot.
  Pinned by
  `tests/unit/test_deploy_network_watchdog.py::test_the_installer_restarts_the_timer_so_a_new_schedule_takes`.

### Operational

- The deploy workflow already re-runs `deploy/host/install-network-watchdog.sh` on
  every merge, which now reloads the timer as well as the script; after this
  release confirm `systemctl list-timers sccp-network-watchdog.timer` shows a
  `NEXT` inside the coming minute rather than a countdown of `OnUnitActiveSec`
  origin.
- After the next incident of this shape, `journalctl -b -1 -u
  sccp-network-watchdog.service` is the first thing to read: if it is empty the
  fault was the schedule, if it is full of rungs the fault was upstream of the
  guest.

## [0.80.3] - 2026-12-19

Testnet games all ended after a handful of plies. Of 3,490 finished relay
sessions, 3,100 ended in `time_forfeit`, with the mode between 5 and 20 plies,
and witness receipts showed miners taking 60–140 seconds per move on a ten-minute
clock. The relay rewrote its entire JSON store on every join, move, result and
flag: with thousands of finished sessions the document was tens of megabytes,
each dump held the relay lock for seconds and the miners' requests queued until
their clocks ran out. Keeping the last finished games gives the same co-signing
and transcript behaviour with a store whose write cost no longer grows with the
chain's history.

### Fixed

- **The relay's store keeps a bounded history of closed sessions
  (`miner/relay_store.py`, `miner/matchmaker.py`).** Finished and abandoned sessions are retained up to
  `CLOSED_SESSION_HISTORY` (64); pending and active sessions are never pruned. A
  store loaded from an older relay is compacted once at startup, and a closed
  session is stamped after every session already closed so games finishing in
  the same second prune in finish order. Pinned by
  `tests/unit/test_relay_flow.py::test_relay_store_keeps_only_a_bounded_closed_history`
  and `tests/unit/test_relay_flow.py::test_closed_history_pruning_never_drops_an_open_session`.
- **The Play page polls only open matches (`web/src/views/Play.tsx`).** It asked
  for every session every two seconds, which made the relay render and send its
  whole finished history to each browser; it now asks for `pending` and
  `active` and follows the seat's last match by id so a finished game remains
  visible for co-signing and proof announcement.

### Operational

- Restart the testnet relay on this release. Its existing `/stack/relay-state.json`
  is compacted on load, so no volume reset is needed; existing active sessions
  resume and drain once moves are no longer serialised behind the full-store
  dumps.

## [0.80.2] - 2026-12-18

The testnet chain stopped at height 573 for 15 hours while the node answered
requests and its CPU stayed pegged. The node's in-process settlement miner had
been retrying the same proof-carrying block every poll: the mempool held more
than the 1 MiB block cap, `Mempool.select_transactions` spent the whole
`max_block_bytes` allowance on transaction bytes alone, and `BlockBuilder` then
added the header, coinbase and proof on top. `connect_block` refused every
attempt as oversized. The ingest call sat outside the candidate `try` in
`NodeMiner.mine_once`, and `NodeMiner.run` swallowed its exception without
logging, so the heartbeat candidate behind it was never tried and no line
explained the stall.

### Fixed

- **Block selection leaves room for the rest of the block
  (`miner/block_builder.py`, `chain/mempool.py`).** The builder now sizes a
  skeleton from the provisional header, coinbase and selected proofs, passes
  the remaining bytes to `Mempool.select_transactions`, and verifies the
  finished block against `max_block_bytes` (shrinking the budget once if an
  estimate was exceeded). Selection also counts the JSON commas between
  transactions. A full mempool now produces a block that fits the cap and
  settles instead of failing validation forever. Pinned by
  `tests/unit/test_block_builder.py::test_a_proof_block_stays_under_the_block_cap_when_the_pool_is_full`.
- **One refused candidate no longer aborts the settlement miner
  (`node/miner.py`).** Build and ingest failures are caught per candidate, so
  the miner moves on to other proof winners and finally to its own heartbeat
  candidate. `NodeMiner.run` records an unexpected failure through `_note`
  instead of silently swallowing it. Pinned by
  `tests/unit/test_node_miner.py::test_the_miner_tries_another_candidate_when_ingest_refuses_one`.

## [0.80.1] - 2026-12-17

The testnet node stopped answering while its miners, relay and traffic
generator kept polling. Every `GET /v1/transactions/{txid}` walked
`Chain.main_chain()` from genesis and recomputed `txid()` for each body item
until it found the id -- seconds of pure-Python SHA-256 hashing per request on a
chain of a few thousand blocks. In two `py-spy` dumps of the wedged process all
40 AnyIO worker threads (the pool every sync endpoint shares) were inside
`NodeService.transaction`'s `txid` generator, so `/v1/status`, block and
finality requests queued behind transaction lookups and never ran.

### Fixed

- **Confirmed-transaction lookups hash the chain once instead of per request
  (`node/txindex.py`, `node/service.py`).** `NodeService` now keeps a
  `TransactionIndex` mapping `txid` to `(height, block_hash, transaction)` on
  the adopted branch. It is filled when the node opens, extended as blocks are
  ingested or adopted, and rebuilt from the current adopted branch after a
  reorg; a lookup, hit or miss, is a dictionary read. Pinned by
  `tests/unit/test_api.py::test_a_confirmed_transaction_lookup_is_an_index_read_not_a_chain_scan`
  and
  `tests/unit/test_api.py::test_the_transaction_index_follows_a_block_adopted_later`.

## [0.80.0] - 2026-12-16

The timeout-dispute path could be abused with a move signed offline: `validate_dispute` checked only a seat signature and a ply greater than the claimed last move, while the claim's later `WinProof` could be denied by an unauthenticated transaction at the cost of one fee. Witness receipts were not required, a disputed claim could be re-opened for a fresh deadline, and there was no way for the claimant to prove that the disputed move was never accepted. This release hardens all four gaps as a consensus change.

### Added

- **`timeout_dispute` now carries acceptance evidence.** The accused's signed move must be at exactly `last_move.ply + 1` with the correct network, seat, turn parity and signature, and must be accompanied by a witness-signed `MoveReceipt` and a hybrid `StreamCheckpoint` of kind `receipt` over `receipt_root(network, receipt)` (`chain/timeout.py`, `protocol/commitments.py`, `protocol/clocks.py`). Both receipts and checkpoint require `clock_witness_quorum` eligible, independent witnesses; a forged offline move has no such receipt.
- **Optional, slashable dispute bond.** `NetworkParams.timeout_dispute_bond` (10 ZQWX on devnet/testnet/mainnet; part of `rules_hash`) is locked when a dispute is accepted. It is returned after an unanswered answer window via the deterministic block-start sweep (`timeout.release_dispute_bonds`) and burned when the claimant disproves the dispute.
- **`timeout_answer` rebuttal.** The claimant can answer a pending dispute with flag `clock_evidence` at the disputed ply whose witness-signed `received_at_ms` is no later than the move receipt's. That proves the game was already flagged when the move arrived, so the move was not accepted; the baseless dispute bond is burned and the claim is restored to finalisable (`chain/timeout.py`, `chain/tx.py`, `chain/block.py`, `chain/mempool.py`).
- **Durable one-claim-attempt-per-match rule.** `State.timeout_claim_attempts` records `match_id -> claim_id` and survives pruning the claim record, so a disputed claim cannot be re-claimed in a war of attrition. Claims and clock-witness registration remain bond-free, keeping the `NO_BOND.md` ethos: only the optional dispute action carries a stake.
- Pinned receipt-root, dispute-evidence, bond, answer, snapshot and block-sweep tests in `tests/unit/test_chain_timeout.py`.

### Changed

- **Timeout lifecycle and wire formats.** `timeout_dispute` payload keys are now `claim_id`, `move`, `move_signature`, `receipt`, `checkpoint`, `public_key`; `timeout_answer` uses `claim_id`, `clock_evidence`, `public_key`. `StreamCheckpoint.kind` adds `receipt`. `TimeoutClaimRecord` moved to `chain/timeout_record.py` and records the dispute deadline, answer, bond and evidence so snapshots round-trip the full lifecycle.
- **`rules_hash` moved, so genesis pins and the shipped genesis documents were regenerated.** `timeout_dispute_bond` is consensus-relevant; `genesis/{devnet,mainnet,testnet}.json` and `NetworkParams.genesis_hash` carry the new hashes (devnet `381b6ba3…`, mainnet `3624d3b8…`, testnet `c9d48160…`).
- Protocol, threat-model, whitepaper, no-bond and economics documentation updated for the new lifecycle and the optional dispute bond.

### Operational

- This is a rule-set change: deploy fresh devnet/testnet genesis documents (or coordinate the reset), and update nodes, relays and fixtures together. Claims remain bond-free; disputes submitted after the upgrade need a witness-signed receipt/checkpoint and must fund `timeout_dispute_bond`.

## [0.79.4] - 2026-12-16

The testnet still produced almost no new games per epoch even though miners were
polling and the relay answered `/v1/status`. The relay held thousands of
finished sessions in its store. Every miner tick called `GET /v1/matches`
without a status filter, so the relay built a full `MatchView` for every
historical session and serialized tens of megabytes per poll. The status-filter
route existed, but it filtered *after* `Matchmaker.matches()` had rendered the
entire history, and `/v1/status` also rendered every session just to count them.
With six seats, three witnesses, the relay healthcheck and the traffic
generator all polling a two-vCPU box, the relay's CPU was saturated; miner polls
and move posts became slow enough that game clocks expired, and the round's
matches were flagged before new games could be played through.

Match listing now filters statuses before rendering any session, and `/v1/status`
counts sessions without building views. `RelayClient.matches()` sends repeated
`status` parameters, the miner polls only `pending` and `active`, and any match
the miner already knows is fetched by id once it leaves the open list so results
are still co-signed, proofs built, and timeout claims assembled. The relay's
startup banner likewise uses the unrendered count.

### Fixed

- **A relay with a long history serialized every session on every poll
  (`miner/matchmaker.py`).** `Matchmaker.matches(statuses=...)` filters before
  `MatchSession.view()`, the HTTP route passes the requested statuses through,
  and the new `Matchmaker.counts()` backs `/v1/status` and the CLI startup line
  without rendering views. Pinned by
  `tests/unit/test_relay_flow.py::test_filtered_listing_does_not_render_excluded_sessions`.
- **Miners downloaded the whole match history each tick
  (`miner/engine_miner.py`).** `RelayClient.matches(status=...)` encodes the
  open-status filter and `EngineMiner` follows up known closed matches by id.
  Pinned by
  `tests/unit/test_relay_resilience.py::test_the_relay_client_requests_only_open_matches`
  and
  `tests/unit/test_miner_loop.py::test_a_closed_match_is_followed_up_by_id_when_the_relay_lists_only_open`.
- **`engine_miner.py` crossed its 1,710-line size budget while adding the
  filtered poll.** The HTTP transport seam (`_HttpClient`, `RelayClient`,
  `RelayPool`, `NodeClient`) now lives in `miner/clients.py`; `engine_miner`
  re-exports the public names, so callers and test monkeypatches are unchanged.

### Changed

- **`verify_win_proof` now meets the complexity bar (`protocol/verification.py`).**
  The 58-branch verifier is an orchestrator over private stage helpers for
  network/variant binding, beacon, certificate, opening, roster/pairing,
  signatures, replay, fields, evidence, proof id and uniqueness (audit `P-03`).
  Check order, failure reasons and messages are unchanged; the `# noqa: C901`
  waiver is gone and `tests/architecture/test_complexity_ratchet.py` passes.

### Documentation

- **The `A-18` custodian-handoff gate is withdrawn (`MAINNET_BLOCKERS.md`,
  `META_ANALYSIS_12_9_26.md`, `ONBOARDING.md`, `BOOTSTRAP.md`).** The premine and
  its template keys were removed on 2026-11-30; the onboarding reserve is
  protocol-owned with no private key, and `BOOTSTRAP.md` is pre-11/30 history.

### Operational

- Redeploy the testnet relay and the miner seats so polls use the filtered list;
  no store migration is needed and existing sessions are kept.

## [0.79.3] - 2026-12-15

The testnet relay stopped producing new games and answered 502 through
`/relay/` while the node stayed healthy. The stall was a zero-ply Chess960
timeout: a Chess960 opening has no moves, so a seat that joined and never moved
could run its clock to zero at ply 0. The flag path then tried to finish the
game with a `time_forfeit` result whose `plies` field was 0. `GameResult`
requires at least one ply (a time-forfeit PGN with no moves is not a game), so
validation raised inside the sweep after the session had already been marked
with a flag. Every later read ran the same sweep and failed at the same place;
the healthcheck saw a failing `/v1/status`, autoheal restarted the relay, and
the active zero-ply session reloaded from the store only to crash again. The
result was a relay that stayed unhealthy behind nginx's 502 while the chain and
node were fine.

A flag at ply 0 is now a no-show, not a forfeit: the session is abandoned, the
flagged seat's no-show count is incremented, and no result, PGN, or flag
receipt is written. `_finish_locked` also refuses to finish a zero-ply game, so
a resignation before the first move returns a clear relay error instead of
tripping the same validation, and the relay's background service loop now logs
and survives unexpected exceptions instead of dying silently.

### Fixed

- **A Chess960 timeout before the first move crashed every relay read
  (`miner/matchmaker.py`).** `_flag_locked` abandons a zero-ply clock expiry as
  a no-show and `_finish_locked` guards against zero-ply results. Pinned by
  `tests/unit/test_relay_timed.py::test_a_chess960_flag_before_the_first_move_is_a_no_show`.
- **The relay's service thread died on non-`SccpError` exceptions
  (`cli/matchmaker.py`).** The sweep loop now reports unexpected failures and
  keeps running.

### Operational

- Restart/redeploy the testnet relay so any active zero-ply Chess960 session in
  `relay-state.json` is swept to `abandoned`; new games resume on the next
  round.

## [0.79.2] - 2026-12-14

The testnet still opened no new games, and the remaining cause was a wedged
miner nonce sequence rather than roster pairing. On-chain history showed three
of the four miners' last on-chain transactions were followed by two
`timeout_claim` transactions accepted into the mempool but never mined. A block
reset then dropped the claims when an earlier transaction for the same sender
expired (a reveal at an epoch boundary), leaving the chain's account nonce below
the claims' nonces. The pipeline remembered each submitted claim by match id and
kept reserving `claim.nonce + 1` in `_next_nonce` even though the node no longer
held the transaction, so every later availability was built at a nonce such as
331 while the chain stood at 328 and the node refused it as ahead of the account
nonce. The miner fell out of every roster permanently while the one miner that
never queued a claim kept producing availability and reveal transactions.

Claims are now reconciled against `GET /v1/transactions/{txid}` before nonces are
handed out: a remembered claim the node no longer reports is forgotten, an
included claim stops reserving its nonce, and a failed lookup does not block
availability submission. Restarting the miners clears the stale in-memory
claims; the reconciliation stops the wedge from recurring when a block reset
drops a claim again.

### Fixed

- **A dropped timeout claim wedged a miner's nonce sequence
  (`miner/epoch_pipeline.py`).** `_next_nonce` now ignores included claims and
  `step`/`submit_timeout_claim` drop claims the node no longer has pending or in
  a block. Pinned by
  `tests/unit/test_epoch_pipeline.py::test_a_dropped_timeout_claim_does_not_wedge_the_nonce_sequence`
  and `tests/unit/test_epoch_pipeline.py::test_a_pending_timeout_claim_still_reserves_its_nonce`.

### Operational

- Existing testnet miner processes must be restarted (redeployed) to clear the
  stale nonce reservations in memory before they can submit availability again.

## [0.79.1] - 2026-12-13

0.79.0 fixed the boundary replay that made the testnet look wedged, and the
deployed chain kept producing blocks -- but it still opened no games. The live
state at height 2765 named the real shape: epoch 553's roster held one standard
seat and one Chess960 seat, every recent block was a one-transaction heartbeat
from the node's own miner, and the newest game was at height 447 (epoch 81).
The chain was not stalled; its roster could not produce a legal match.

A proofless block carries exactly one transaction (PROTOCOL.md 12.2), so a
five-block epoch can finish two seats' worth of `availability`+`reveal` pairs and
no more. The six-seat deployment has four standard seats and two Chess960 seats,
and pairing is within a variant. Selection completed whichever two seats the
height rotation reached; when those were one of each variant the next roster had
no legal pair, no game opened, no proof was won, and every block stayed
proofless -- so the larger transaction budget a proof-carrying block has never
arrived to break the loop. It repeated until the deployed relay itself stopped
answering through `/relay/` (502 at diagnosis time); a redeploy restarts it.

Selection now groups the seats it can still finish for the next epoch by variant
and spends the epoch's slots on one pairable variant before any seat that would
leave the roster without a legal match. A seat already revealed for the epoch
anchors the choice, so a pair is not abandoned halfway; the pairable variants
rotate by epoch so both kinds of chess get their turn. The existing
rank/fee/height-rotation order still decides inside that group, and the ordering
remains a pure function of the pool and height, so two nodes build the same body.

### Fixed

- **An epoch's two completed seats could be different variants
  (`chain/mempool.py`).** Five one-transaction blocks complete at most two seats,
  and the relay pairs only within a variant, so a standard + Chess960 roster
  produced no game and therefore no proof. Selection now prefers the seats of
  one pairable variant, anchored by any seat already revealed for the epoch and
  rotating between pairable variants by epoch. Pinned by
  `tests/unit/test_chain_mempool.py::test_an_epoch_of_heartbeats_finishes_a_same_variant_pair`:
  the six-seat, two-variant pool that previously finished one standard and one
  Chess960 seat must finish two seats of the same variant.

### Operational

- The deployed relay answered **502** through
  `https://app.proofofchess.com/relay/v1/` at diagnosis time while the node on
  `/v1/status` was healthy. The roster fix is necessary but not sufficient until
  the relay is restarted; capture `docker compose logs --no-color relay` before
  or during the redeploy if it fails again.

## [0.79.0] - 2026-12-12

The testnet's miners were alive and not producing games: the chain sat at a
height while `/v1/status` answered, which is the shape 0.78.0 had just moved
rather than removed. That release keeps the last sixteen epoch boundaries
resident so the finality walk reads its boundary instead of replaying to it --
but it kept the wrong sixteen blocks. `Chain._boundary_hashes` counted back from
`height - height % epoch`, which is the *first* block of the current epoch, while
the walk starts at `checkpoint_height_for_tip`, which is the *last* block of the
last completed epoch: the checkpoint height finality is defined at. At height 928
the walk asked for the state at 924 and the resident set held 925, 920, 915, ...,
so `state_of(924)` reconnected 921 through 924 -- four blocks of PGN replay and
state validation, every block, on the same two vCPUs as the miners themselves. A
boundary read that 0.78.0 reported as a dict lookup was still a replay; it was
just a shorter one, and it repeated every poll.

`_boundary_hashes` now starts at `checkpoint_height_for_tip` and steps back one
epoch, so the retained set is exactly the heights the walk asks for and the
state a settled checkpoint needs is the one that was kept. No consensus change:
`rules_hash` is unmoved and no genesis document is regenerated.

### Fixed

- **The retained boundary set held each epoch's first block, not its last
  (`chain/chain.py`).** The finality walk reads the epoch-end state, so the
  epoch-start block it retained was never the state `state_of` was asked for:
  every boundary read replayed from the epoch start to the epoch end, and since
  the walk runs on every miner poll, so did that replay. `_boundary_hashes` now
  derives its heights from the same `checkpoint_height_for_tip` the walk uses,
  which makes the retention set and the read set the same set. Pinned by
  `tests/unit/test_chain_chain.py::test_the_retained_boundary_is_the_last_block_of_its_epoch`:
  a five-block epoch mined to height 11 must keep the boundary at 9 and must not
  keep the epoch-start block at 10.

## [0.78.0] - 2026-12-11

The 502s on the deployed testnet were a restart loop with a seven-minute period,
and the seven minutes were the health check's own budget: `start_period: 300s`
plus `retries: 12` ten seconds apart. `autoheal` was killing a node that was not
wedged. `docker inspect` showed the node's `StartedAt` moving on a 300+120s
cadence, `journalctl` showed the container rejoining the network at 15:09, 15:16,
15:23, 15:30, 15:38, 15:45, 15:53, 16:00, 16:07, 16:15, 16:22 and 16:29, its last
log line was uvicorn's `timeout graceful shutdown exceeded`, and the autoheal
sidecar's log named the reason plainly: `found to be unhealthy - Restarting
container now with 30s timeout`.

A `py-spy dump` of the live process named the work. Two worker threads were
inside `connect_block` reconnecting blocks 924 and 929, one re-verifying a drand
signature in `py_ecc`'s pairing (`_quicknet_signature` ->
`drand_signature_valid`) and one replaying a PGN in `sccp/chess/pgn.py`; the
stack below both was `Chain.state_of` <- `CheckpointWalker._settle` <-
`_walk` <- `latest` <- `NodeService.finality_view` <- `GET /v1/finality`. The
relay, the two witnesses and the explorer poll that route, so it is never quiet
-- and every one of those calls was walking. A walk is cached by tip, but the
cache is written *after* the walk, so a burst reads a miss and walks in parallel:
forty anyio workers, each spending seconds of pure-Python BLS and chess replay,
on a host with two vCPUs shared with four miners, two witnesses and a traffic
generator. `/v1/status` is a `def` route, so it queued behind them in the same
pool, and measured 36-40 seconds from inside the host against an 8s health-check
timeout. The node was slow, not dead; the check said otherwise, and the restart
it triggered emptied the very caches the burst was filling. Same shape as the
relay's 1,993 restarts: it exits when the node refuses a connection, and every
restart re-runs its own setup on the same starved CPUs.

`CheckpointWalker.latest` now takes a lock, and the tip key is read on both sides
of it: the first caller walks, the ones that arrived with it return that walk's
answer. The answer is unchanged -- the walk is a pure function of the branch and
every waiter is asking about the same branch -- so this is the cost of the answer
arriving at forty threads at once, not its content. `GET /v1/status` moved from
`def` to `async def`, which puts it on the event loop instead of the worker pool:
a body that waits on nothing should not be able to queue behind one that waits on
seconds. Those two are the fix; the compose health check went from
`timeout: 10s / retries: 12 / start_period: 300s` to `15s / 30 / 900s` as the
backstop, because a cold boot really does replay `chain.sqlite` -- connecting a
block verifies its drand pairing and replays its PGNs -- and the old budget
interrupted that replay rather than surviving it.

Then the walk itself turned out to be the deeper problem. `Chain.state_of` keeps
four states (`DEFAULT_STATE_WINDOW`), so a boundary more than four blocks behind
the tip has no state to read and is rebuilt by replaying from genesis --
re-verifying a drand BLS pairing at every epoch boundary and replaying the PGN of
every proof those blocks settled. On the testnet, at height 928 with the finalised
height at 919, `GET /v1/finality` was still unanswered after 90 seconds while
`/v1/status` answered in 8-40ms. Serialising the walk bounded the CPU but left
every caller holding a connection for a replay, and the miner thread was holding
one of them, which is why the chain sat at 928 producing nothing.

So the node no longer walks on a caller's thread. `CheckpointWalker.current()`
returns the checkpoint the last walk produced and `refresh()` starts the next walk
on a background thread, single-flight; the route and the miner poll both read the
cache and are answered in milliseconds. What that trades is up to a block of
finality latency in a read endpoint that already reports its own lag.

No consensus change: `rules_hash` is unmoved and no genesis document is
regenerated. This is the node's read path and its supervisor.

### Fixed

- **A burst of `GET /v1/finality` walked the epoch boundaries once per thread
  (`node/finality.py`).** `latest()` memoised by tip but published the memo after
  the walk, so concurrent callers all missed and all replayed. It is serialised
  now, with the key re-read under the lock so a waiter returns the walk it waited
  for. The regression is
  `tests/unit/test_node_concurrency.py::test_a_burst_of_finality_reads_walks_the_boundaries_once`:
  eight threads behind a barrier, and the count of walks must be one.
- **The walk ran on the caller's thread, and on a chain this size it cannot
  finish there (`node/finality.py`, `node/service.py`).** Serialising the walk
  stops a burst from paying for itself forty times over, but it does not make one
  walk cheap: `Chain.state_of` keeps four states (`DEFAULT_STATE_WINDOW`), so a
  boundary a hundred blocks back replays from genesis, and a replay re-verifies a
  drand pairing at every epoch boundary and replays every PGN the blocks settled.
  Measured on the testnet: `GET /v1/finality` unanswered after 90s, while
  `/v1/status` answered in 8-40ms — the node was healthy and its finality route
  was not. `CheckpointWalker` now splits the answer from the walk:
  `current()` returns what the last walk produced and `refresh()` starts one on a
  background thread, single-flight, so the route and the miner poll are answered
  from the cache and a cold walk costs a stale checkpoint instead of a timed-out
  request. The served checkpoint is still a real boundary of this branch, so the
  attestations collected for it still apply. Pinned by
  `tests/unit/test_node_concurrency.py::test_a_read_answers_from_the_cache_while_a_walk_is_in_flight`
  and `test_the_read_path_serves_the_answer_the_last_walk_produced`.
- **A boundary read replayed the branch from genesis (`chain/chain.py`).**
  `Chain` retained four states (`DEFAULT_STATE_WINDOW`), and the finality walk
  wants the state at an epoch boundary, which is older than that on any chain with
  a real epoch — so `state_of` rebuilt it by reconnecting every block from
  genesis, re-verifying a drand pairing at each epoch (35ms a pairing, measured)
  and replaying every proof's PGN. That is the work the 90-second `/v1/finality`
  was doing. The last `DEFAULT_BOUNDARY_STATES` (16) epoch boundaries now stay
  resident alongside the tip window: the node computed those states when it
  connected the blocks, so keeping them turns the walk's replay into a dict
  lookup, and at a five-block epoch it covers eighty blocks — more than the lag a
  healthy chain sees. Memory cost is sixteen states, which is single-digit MB
  against a node that sits at 304MB. Pinned by
  `tests/unit/test_chain_chain.py::test_an_epoch_boundary_state_stays_resident_for_the_finality_walk`,
  which counts `connect_block` calls during the read and asserts there are none —
  and that turning the set off brings the replay back.
- **The node's health check shared a thread pool with the node's most expensive
  read (`node/api/node.py`).** `GET /v1/status` is `async def`, so it answers from
  the event loop while every worker is inside a finality walk. Pinned by
  `tests/unit/test_node_concurrency.py::test_the_status_route_answers_off_the_worker_pool`,
  which asserts the registered endpoint is a coroutine function.
- **The health check's budget was shorter than the work it was measuring
  (`docker-compose.yml`).** 300s + 12 x 10s is exactly the seven-minute restart
  cadence observed on the testnet; 900s + 30 x 10s survives a cold boot and a
  finality burst.
  `tests/unit/test_deploy_compose.py::test_the_node_healthcheck_covers_a_replay`
  now pins both numbers, not just the start period.

## [0.77.0] - 2026-12-10

A testnet that could not open a game. The mempool ordered a block body by fee
alone, and a proofless heartbeat block carries exactly one transaction
(`PROTOCOL.md` 12.2) -- an epoch is five of them. The traffic drip that keeps the
clock moving pays `min_fee * 10`, so it won the first slot of every heartbeat
epoch and the four that were left paid for four *different* seats'
availabilities: five transactions, no completed `availability`+`reveal` pair, an
empty roster, no match, no game, no proof -- and so another proofless block. The
height kept climbing through epochs that could not have produced a game.

`chain/mempool.py: selection_rank` ranks a transaction by what the epoch cannot
get back before it ranks it by fee: the window-closing types (`reveal`,
`timeout_claim`, `timeout_dispute`) first, the roster commitment
(`availability`) second, everything else third. Inside a rank, fees and the
height-rotated turn still decide, and a sender's nonces are still taken in order,
so a reveal cannot precede the availability it depends on. The rank is a pure
function of the transaction type, so two nodes with the same pool and height
still build the same body.

The regression is the epoch itself:
`tests/unit/test_chain_mempool.py::test_an_epoch_of_heartbeats_still_completes_a_matchable_pair`
runs a six-seat testnet pool through a five-block proofless epoch with the drip
transfer pending and asserts two seats end up holding both halves of the pair;
under the old order it finishes none of them. `selection_rank`'s own mapping is
pinned per type, and `tests/architecture/test_size_budgets.py` is unmoved: this
is node policy, not consensus -- `rules_hash` does not change and no genesis
document is regenerated.

### Fixed

- **A proofless epoch could starve the roster, and with it every game
  (`chain/mempool.py`).** Selection sorted by `(-fee, height-rotated sender)`, so
  a single transaction paying above `min_fee` -- the node's own traffic drip is
  exactly that -- took the one slot a proofless block has, every block, for as
  long as it stayed pending. Nothing about the pool was invalid; the ordering
  simply spent the epoch's five slots on the first of every seat's two
  transactions, which completes no seat and matches no game. Ordering by type
  before fee fixes the starvation for all three classes at once: an availability
  now always precedes a transfer, and a reveal always precedes anything that can
  wait for a later epoch. A sender that submits both halves of its pair keeps
  them adjacent in the queue, so consecutive blocks finish one seat rather than
  splitting five slots across five seats.

- **The `docker smoke` job could not pass (`tests/e2e/test_container_smoke.py`).**
  Both failures were fixture facts that went stale while the job was the only
  thing exercising them, not shipped behaviour. The node fixture binds
  `--host 0.0.0.0`, which `node run` now refuses in plaintext unless a proxy is
  declared -- docker-compose.yml's node passes `--i-terminate-tls-elsewhere` for
  its nginx front end, the fixture did not -- so the container exited 2 before it
  served and the status route was `ECONNREFUSED` for the whole boot window; it
  passes the same flag now. The DEX case asserted the creator's LP shares equal
  `total_shares`, which was only true before audit H-01 stopped crediting the
  pool's locked floor to its creator (`NetworkParams.minimum_liquidity` since
  0.76.0): `total_shares` still counts the floor, so the case now asserts
  `dex.initial_shares` for the total and the total less
  `DEVNET.minimum_liquidity` for the creator.

## [0.76.0] - 2026-12-09

The documentation batch for the 2026-12-08 goal audit, two of the small
structural items the earlier audits left open, and the two P1 rows that were
waiting on a decision rather than on time: the coordinated consensus bundle and
the post-quantum genesis decision.

It also closes the coverage half of `T-01`. The consensus core's floor goes
86% → 92%, and it goes up because the missing tests were written rather than
because the number moved: twelve refusal suites took `sccp.chain` +
`sccp.protocol` from 86.9% to 92.20% and the suite from 1,909 to 2,158 tests.

The bundle is the part to read carefully. It changes three consensus rules at
once, on purpose, so the `rules_hash` moves once and the genesis documents are
regenerated once: the pool floor becomes `NetworkParams.minimum_liquidity`, the
fee gains a ceiling (`NetworkParams.fee_ceiling` and a signed `max_fee` payload
key), and finality attestations become bounded in age
(`NetworkParams.attestation_window_epochs`), which is what finally lets a node
prune epoch records. Every pinned genesis hash therefore moves: mainnet
`4dbbfd2f…` → `0c513d62…`, testnet `c32caa5a…` → `1c657b8b…`, devnet `abef67ac…` →
`397ecd0d…`. Address versions, keyfile versions and the signature blob do not
change.

`docs/design/ONBOARDING.md` is the new live page for the onboarding mechanism --
the bootstrap window, the proof-aware retarget, the softer availability windows,
the onboarding reserve and the fee burn -- which until now existed only in a
document the README called history and, in part, nowhere at all.

### Added

- **A live design page for the onboarding mechanism (GA-12-02, GA-12-03,
  GA-12-04, GA-12-07).** `docs/design/ONBOARDING.md` states the mechanism and,
  for the first time in one place, its limits: the reserve fills at 10% of each
  fee, so one sponsored newcomer takes ~27-30 settled fee-paying transactions
  (probe 2 of the 12/08 audit measured 1,000 units after ten `min_fee`
  transfers); identity creation is free at the margin and bounded by the
  network's fee volume rather than by anyone's capital; and the first 101 mainnet
  blocks pay 5,050 ZQWX with no proof required. `README.md` §1, §3.3, §8 and the
  capability matrix, `REBOOTSTRAP.md`, `ECONOMICS.md` §8, `WHITEPAPER.md`
  §onboarding, `PROTOCOL.md` §5 and `IMPLEMENTATION_PLAN.md` §3.2 now point at
  it, and ten `(docs/design/BOOTSTRAP.md)` code docstrings point at it instead of
  at the historical page.
- **The import graph is pinned as acyclic (SYSTEM_DESIGN_AUDIT_12_3_26 §2.1).**
  `tests/architecture/test_module_graph.py` extracts the import-time dependency
  graph of `src/sccp` from the AST and fails on any cycle, so the `import
  sccp.node` inside `chain/` that the audit said nothing would catch is now a
  failing test. It skips `if TYPE_CHECKING:` blocks and function-local imports --
  and tests that it does, because `sccp.errors` is exactly that case: it names
  `chain`, `light` and `protocol` failure classes for annotations only and must
  keep loading none of them at runtime.
- **Twelve refusal suites for the consensus core (`T-01`).** Each one is the
  *other* half of a module whose happy path was already covered, so the suite now
  pins what the code refuses as well as what it accepts:
  `test_chain_genesis_document` (one case per shape the genesis parser and
  applier refuse, because a genesis hash is a network's identity),
  `test_verification`'s proof and context refusals (certificate binding, seat
  binding, replay, duplicate claims), `check_proof`'s own rule set in
  `test_chain_block` (variant, roster, winner-is-miner, claim window, low-ply,
  duplicate settlement), the timeout claim/dispute/slash evidence,
  `test_beacon_refusals`, `test_clocks_refusals` (control tags, control bounds,
  move bounds, checkpoint witnesses), `test_pairing_refusals`,
  `test_opening_ref_refusals`, `test_state_tree_refusals` (proof steps, leaves and
  branches), `test_chain_record_validation` (a snapshot is an input, so every
  record in it re-validates), `test_chain_pool_math` (idempotent removals,
  cross-network proofs, `Difficulty` bounds) and `test_protocol_model_refusals`
  (the model layer raises `ValidationError` where the chain raises
  `ProtocolError`).

### Security

- **The witness service refuses to co-sign a match it is a seat in
  (`DEEPSEEK_AUDIT_12_8_26` §8.6).** `WitnessService._is_seat` compares its own
  address to the certificate's two seats and, on a match, records a refusal and
  skips the fetch instead of signing a bundle no miner could settle: the chain
  already discards a seat's clock evidence (`clocks.independent_witness_keys`,
  `H-03`), so the signature was only wasted work. `tests/unit/test_witness.py`
  covers it by running a witness whose key is the white seat of the match it is
  asked to observe.

### Fixed

- **A claim could name its own claimant as the flagged seat (`chain/timeout.py`).**
  The "a seat cannot flag itself" refusal compared `flagged`, a colour, with
  `claim.last_move.seat`, an address, so it could never fire -- and nothing after
  it caught the case either: `claimant_ms` is read from the seat *other* than the
  flagged one, so a receipt naming the claimant passed both clock checks. Such a
  claim really was accepted, against nothing worse than well-formed evidence: a
  real, witness-signed receipt of the claimant's own zero clock
  (`tests/unit/test_chain_timeout.py: test_a_seat_cannot_flag_itself`, which fails
  with "DID NOT RAISE" on the old code). The comparison is now
  `final.seat == claim.last_move.seat`, address against address.

  The accepted claim opened a record whose `accused` is the claimant itself, and an
  open claim on a match blocks every other one for the whole dispute window
  (`timeout.py:215`), so the effect was a self-inflicted forfeit record plus an
  hour (mainnet) in which the opponent could not file a genuine claim. No claim
  that honest play produces changes verdict -- the claimant is the seat that signed
  the last move, and a receipt naming that seat says nothing about the opponent.
  `rules_hash` does not move (it hashes `NetworkParams`), and 0.76.0 is still
  before genesis, so no activation height is needed.

### Changed

- **The consensus-core coverage gate is 92%, not 86% (`T-01`).** The floor lives
  in three places and they move together: `.github/workflows/ci.yml` (the step CI
  runs), `Makefile: cov-consensus` (the target a developer runs) and
  `tests/architecture/test_coverage_gates.py`, which asserts that CI still gates
  `sccp.chain` + `sccp.protocol`, that no floor is ever *lowered*, and that a
  Makefile target reproduces each one. The measured value is 92.20% over 6,334
  statements and 2,458 branches; the gate now holds that instead of the 86.9% it
  landed at. `docs/audits/META_ANALYSIS_12_9_26.md` records `T-01` as done.
- **`TimeControlPeriod` is exported.** It is the element type of
  `TimeControl.periods` and every caller that builds a multi-period control needs
  it, so leaving it out of `sccp.protocol.models.__all__` made the public model
  surface narrower than the models themselves.
- **`BOOTSTRAP.md` is now pre-11/30 history.** It is retitled, its banner says no
  line in it is a current instruction, its dead `genesis/mainnet-premine.json`
  link is gone and its `8e32ae…` pin is marked retired with the current pin named
  instead. Its §8 (the recovery controls) is the only section that was never
  history, and it moved to `ONBOARDING.md`.
- **The superseded finality weight is out of the prose (GA-12-05).** `NO_BOND.md`
  §4, its §8 parameter table and §10 open decision 2, `THREAT_MODEL.md` §preamble
  and `README.md` §8 now state the shipped rule --
  `max(finality_min_weight, wins)` with the floor at `0` on mainnet and testnet,
  and no `wins_window` field -- instead of `max(1, wins)`, which the code
  rejects because a floor of 1 is the seat-count fallback in disguise.
- **The draw-rate sentence matches the code (GA-12-06).** `README.md` §3.5 no
  longer claims difficulty retargeting accounts for the draw rate: a draw costs a
  round and reaches difficulty only as a slower block interval, and
  `chain/difficulty.py` has no draw term.
- **`ECONOMICS.md` §8 no longer describes a 6-bps premine or a 500 ZQWX bond.**
  Both are gone; the section now points at the window and the reserve, and at
  `NO_BOND.md` for the bond-free model. The same sweep took `WHITEPAPER.md`'s
  remaining bond-cost claims with it -- §16.1's "registration and witness bonds
  are locked capital", §16.3's per-identity fee argument, the self-play sentence
  in §1 -- and the `bond` field that `GET /v1/accounts/{address}` has not returned
  since the bond-free rewrite.

- **The pool floor is a network parameter (`H-01`, `META_ANALYSIS_12_9_26.md` §7).**
  `NetworkParams.minimum_liquidity` (1,000 on the shipped networks) now commits the
  shares a new pool locks, at every on-chain call site
  (`chain/tx.py:_validate_create_pool`/`_apply_create_pool`,
  `wallet/service.py`); `dex.MINIMUM_LIQUIDITY` survives as the pure helpers'
  default and as the shipped value. The one price-setting number in the DEX was
  previously outside `rules_hash`, so a release could have moved it without any
  node noticing at connect. `tests/unit/test_wallet_dex.py` pins both directions.
- **A fee ceiling, stated by the sender and enforced by the chain
  (`BUG_REPORT_12_5_26.md` §11).** Seven value-moving transaction types
  (`transfer`, `create_pool`, `add_liquidity`, `remove_liquidity`, `swap`,
  `swap_commit`, `htlc_lock`) now accept an optional `max_fee` payload key; the
  rule is `min_fee <= fee <= min(max_fee, fee_ceiling)`, checked once for every
  type in `chain/tx.py:_check_fee`. A service or relay that assembles a
  transaction for someone else can no longer raise `fee` past what its sender
  signed, and a network may cap fees outright with `NetworkParams.fee_ceiling`
  (`None` on all three shipped networks: the stated ceiling is the mechanism).
- **Finality attestations are bounded in age, so epoch records can be pruned
  (`L-07` remainder).** `NetworkParams.attestation_window_epochs` (256) refuses a
  checkpoint more than that many epochs older than the block carrying its
  attestations, and `chain/retention.py:prune_epochs` drops every epoch record
  past the window in the same deterministic sweep as the other two retention
  passes. `epochs` was the last write-only map in the ledger; it stayed one only
  because an attestation could name a boundary from any point in history.
- **`PQ-01` is decided: genesis is not blocked for a hash-based third signature
  leg.** `THREAT_MODEL.md` §6 records the decision, the four budgets (wire, CPU,
  dependency, migration) and the freeze-time re-check that can fail; scheme byte
  `0x02` is reserved and refused (`PROTOCOL.md` 10.5,
  `tests/unit/test_pq.py`); `docs/design/PQ_MIGRATION.md` is the standing order of
  work, from the benchmark that prices the leg to the lockstep release that ships
  it. No second scheme, dual-verify path, address version or keyfile version was
  added: the migration is a deliberate change, and the tree says so.

## [0.75.0] - 2026-12-09

The fixes for the 2026-12-09 post-quantum review
(`docs/audits/POST_QUANTUM_REVIEW_12_9_26.md`). Nothing here changes a wire
format, an address version, a keyfile version or a consensus rule: every fix is
documentation, a docstring or a test, so this is a normal upgrade. The review's
one substantive recommendation -- a hash-based third signature leg -- is recorded
as accepted risk with a written trigger rather than shipped, because no released
`cryptography` wheel exposes SLH-DSA.

### Security

- **The module-lattice assumption under ML-DSA-65 is stated, with a trigger
  (PQ-01, PQ-02).** `THREAT_MODEL.md` section 6 now records what was implicit: the
  deployed parameter set is `n = 256, k = 6`; the 2026 quasi-polynomial quantum
  reduction for module lattices applies only above
  `n_0(k) = 2^(6k(2*floor(log2(6k))+14))`, which is ~`2^864` at `k = 6` -- 856 bits
  above what is deployed -- and its bound at `n = 256` is `~2^(c*1.07e8)`,
  vacuous against the ~`2^192` core-SVP design target. It also states that one
  lattice family carries the whole post-quantum guarantee (Ed25519 answers a
  *classical* break only), and names the trigger: a peer-reviewed algorithm that
  makes Module-LWE feasible at the deployed parameters, or a concretely
  instantiable quasi-polynomial variant, freezes value-bearing issuance and moves
  to address version 2 with a hash-based leg. A third leg is **not** shipped:
  `cryptography` 50 and 51 expose `mldsa`/`mlkem` and no `slhdsa`, and a
  hand-rolled SPHINCS+ in consensus code is refused.
- **The epoch beacon and the SHA-256 margins have rows in the threat model
  (PQ-03, PQ-04).** The quantum adversary now includes Shor on the drand
  BLS12-381 pairing: forging a round removes the beacon's free bit and re-opens
  the grinding seal work prices, but buys no spend, result or finality weight,
  because the roster nonces and the recomputed history still bound the draw. The
  hash rows separate the 128-bit *preimage* margin an address actually claims from
  ~85-bit generic collision search (Brassard-Høyer-Tapp, memory-bound), which is
  what the state root rests on. `PROTOCOL.md` 10.5 gained the same distinction.
- **The anchoring argument for the Ed25519 streams is a test, not a paragraph
  (PQ-06).** Moves and clock receipts stay Ed25519, and a result may omit a seat
  signature only through evidence that needs a hybrid witness checkpoint.
  `tests/unit/test_pq.py` now proves the consequence directly: a *valid* Ed25519
  signature over the exact checkpoint payload is refused in place of a quorum
  signature, a witness registered with a classical key cannot contribute one, and
  every anchor is the 3374-byte hybrid blob.

### Fixed

- **The timeout docs no longer claim a slash the chain does not apply.**
  `ECONOMICS.md` §7 still priced "Stall (proven time forfeit)" at 10% of the
  loser's bond and named `chain/timeout.py: apply_stall_slash` -- deleted with the
  bond machinery in 0.73.0 (`NO_BOND.md` §6) -- and `THREAT_MODEL.md` said
  finalising "charges the staller 10% of the miner bond". Both now state the
  shipped rule: the flagged seat loses the game and earns nothing, `finalise_claim`
  touches neither its unvested reward nor its `miner_stats.wins`
  (`forfeit_pending_rewards` is reachable only from `slash_evidence` and
  `slash_equivocation`), and the block that finalises pays the witness quorum
  `witness_time_forfeit_share_bps` of its own subsidy. `NO_BOND.md` §6 now spells
  that out, because "a timeout burns your pending rewards and resets your finality
  weight" is a plausible reading of the equivocation slash and it is wrong: a loss
  is booked as `wins += 0`, and weight is `max(finality_min_weight, wins)`.
  Regression test:
  `tests/unit/test_chain_timeout.py::test_finalising_a_claim_takes_nothing_from_the_flagged_seat`,
  which finalises a claim against a seat holding unvested native and token
  coinbase and three banked wins, and asserts every one of them survives.
- **The at-rest KDF states the margin that actually holds (PQ-05).** The
  `MIN_PASSPHRASE_CHARS` docstring said Grover halves an offline guessing attack
  without saying what the result is. AES-256-GCM caps a quantum key search at
  ~128 bits whatever the passphrase, while scrypt stays a *classical* memory-hard
  function, so the passphrase carries everything below that cap: twelve random
  alphanumerics is ~71 bits, ~35 after Grover. The floor and the design are
  unchanged; only the claim is now precise.

## [0.74.0] - 2026-12-08

The fixes for the 2026-12-08 whole-tree code review
(`docs/audits/CODE_REVIEW_12_8_26.md`, commit `cee6744`). Nothing here changes a
block's *validity* except one parameter default, so this is a normal upgrade
rather than a coordinated one -- with one caveat worth reading: the relay now
refuses to pair an epoch whose clock-witness count it does not know, which is a
behaviour change for a relay started without a node to poll.

### Security

- **A proof flood no longer holds the node's write lock (S-01).** `POST /v1/proofs`
  used to run the whole chess replay inside `NodeService.write_lock`, which is the
  lock `ingest_block` needs, so an expensive admission delayed a peer's block: the
  audit measured 1.45 s of blocked ingest for a 1.5 s replay. `announce_proof` now
  takes the lock only to snapshot the pool's projection, replays against that
  snapshot *outside* the lock, and retakes it for the cheap uniqueness re-check and
  the insert (`Mempool.check_proof` / `admit_proof` / `proof_view`). A duplicate or
  an over-full pool is still refused before any CPU is spent, and two concurrent
  admissions of one game cannot both land. Regression tests:
  `tests/unit/test_node_concurrency.py`; probe: `docs/audits/probes/lock_hold_poc.py`,
  which now prints `ingest_block did NOT wait`.
- **Unknown clock-witness coverage now fails closed (S-02).** `Matchmaker` treated
  "the node did not report `witnesses`" as permission to pair, which is exactly the
  case where a stalled game's flag cannot be settled. It now refuses, logs once per
  epoch, and exposes `witness_coverage`/`witness_coverage_ok` in the relay's
  `/v1/status`. `require_witnesses: false` (`--allow-unwitnessed-rounds`) remains the
  escape hatch, and a document may carry a startup `witness_coverage` for a relay
  that pairs before its first poll; `relay_config_from_chain` fills it in from the
  node it already asked.

### Fixed

- **A block's rewards are computed once, by one function (C-01, C-02, C-03).**
  `settle_block_rewards` now owns the coinbase value, the witness slice, the
  reserve and burn shares and the token rewards, and `apply_block_rewards` makes
  the credits in one order; `open_block_view` advances `height`, `tip_hash`,
  `timestamps` and `proof_counts` for both the validator and the builder. The
  producer and the validator had two copies of the arithmetic that were already
  ordered differently, and the builder primed two of the four fields.
- **`finality_min_weight` defaults to `0` (C-04).** The audit H-05 hole is no longer
  closed by two literal overrides: a `NetworkParams` for `mainnet` or `testnet` with
  a positive floor is refused at load. Devnet keeps its explicit `1`, so its pinned
  fixtures are unchanged.
- **Block validation encodes each transaction once, not three times (P-02).**
  `_check_body` derives the merkle root and the duplicate-id scan from one `txid`
  pass.

### Changed

- **The consensus core has its own coverage gate (T-01).** CI gained
  `--cov=sccp.chain --cov=sccp.protocol --cov-fail-under=86`, the narrower floor the
  review asked for on top of the 85% aggregate. The review's target was 92% and the
  subset measures 86.9% today, so the gate lands at today's floor and only moves up;
  a gate that is red on arrival protects nothing. The floor is reproducible with
  `make cov-consensus` — a gate a developer first meets when a PR goes red is a gate
  nobody can fix — and `tests/architecture/test_coverage_gates.py` pins all three
  floors, so lowering one is a failing test rather than a one-character YAML diff.
- **The type-check covers the tests now, not just the package (T-02).** `files` is
  `["src/sccp", "tests"]`, so a test that calls the node, chain or protocol API with
  the wrong arity, passes a `bytes` where a `str` is expected or reads an attribute a
  refactor deleted is a type error rather than a green test. Reaching zero needed
  three config pieces, not the one-line override the review prescribed:
  `mypy_path = ["src", "."]` (a test's `import sccp` has to resolve from the source
  tree), `explicit_package_bases = true` (without it a `tests/` tree with no
  `__init__.py` gets bare, ambiguous module names, so `module = ["tests.*"]` matches
  nothing — the override could not have worked as written), and a `tests/__init__.py`
  so that `tests.support` is a name nobody else owns: this venv's `site-packages`
  ships its own top-level `tests` package, which shadows a namespace directory. The
  `tests.*` override relaxes `disallow_untyped_defs`, `disallow_incomplete_defs` and
  `disallow_untyped_calls` — pytest fixtures and their helpers are deliberately
  unannotated — and nothing else;
  `tests/architecture/test_typecheck_coverage.py` pins that. CI runs the same whole
  scope: its step is `mypy` with no path argument, because an argument overrides
  `files` and would silently drop the suite from the gate. A narrowed CI scope was
  tried and measured to buy little — cold, the package alone is 3.3 s against 4.7 s
  for the whole scope, while the job's time is the editable install and the four
  pytest invocations — so the check stays where the review asked for it, and the
  ratchet test fails if the CI step ever names a path.
- **The 436 errors were not all style.** The `tests/` pass also fixed two blocks of
  dead test code (`tests/unit/test_chain_state.py` had eight epoch assertions after a
  `return`, and `tests/unit/test_relay_flow.py` defined `_play` twice), tightened four
  `reason` attributes in `sccp.errors` from `object` to the enum they actually carry,
  made `sign_receipt` generic in the receipt it is handed, restored `open_engine`'s
  return type to what it really returns, and added the missing attribute to
  `MockEngine`. Two deliberate stand-ins are now `cast(...)` with a reason instead of
  an unchecked assignment.
- **The size ratchet covers eight modules instead of three (P-01).** `chain/tx.py`,
  `miner/engine_miner.py`, `miner/matchmaker.py`, `chain/block.py` and
  `wallet/service.py` are budgeted at their current size, and `Mempool`,
  `Matchmaker` and `WalletService` gained method-count budgets.
- **The complexity scores in `# noqa: C901  complexity N` are enforced (Y-02).**
  `tests/architecture/test_complexity_ratchet.py` recounts every score with `ruff`
  and fails when the comment understates the real number. Two comments did:
  `verify_win_proof` is 58 (not 57) and `context_from_document` is 32 (not 26).
- **The Docker smoke test runs weekly (Y-01).** `tests/e2e/test_container_smoke.py`
  builds the shipped image and boots a devnet node in it, and no workflow ran it.
  A scheduled `container` job does now; the `slow` and `network` markers, which
  matched no test, are gone.
- **A light client's trust model is written down (C-05).** `docs/design/PROTOCOL.md`
  §14.7 and the `HeaderChain` docstring now say what a headers-only client relies on
  and that on a `seal_bits = 0` network it is its server's reader. The faucet's
  module docstring says the same about its public key (S-03).
- **Hygiene.** The `test_params` test helper is now `default_params` (it was
  collected as a test that asserted nothing), `PytestReturnNotNoneWarning` is an
  error, and `docs/audits/README.md` is an index of every audit with ISO dates, the
  finding IDs it opened and where each was last re-checked (T-03, Y-03).

### Added

- **Four property suites for the functions that are pure (T-04).**
  `tests/property/test_state_tree_properties.py` (order independence, presence and
  absence proofs, delete), `test_fork_choice_properties.py` (fork choice is a strict
  total order over work then hash), `test_difficulty_properties.py` (a slow window
  never makes the next block harder, a fast one never makes it easier, a short
  window is refused) and a header round-trip in `test_serialization_properties.py`.
  The header strategy generates `seal_nonce` up to `INT_MAX` rather than `2**64`,
  which is one past what the canonical encoding accepts.
- **The builder and the validator now meet on generated input (review §6).**
  `tests/property/test_builder_validator_properties.py` mines with the real builder
  and hands each block to the real `connect_block`, which is a different code path:
  it re-derives the state root, recomputes the coinbase from the body and refuses a
  disagreement. Four properties over generated bodies (0-4 transfers, fee and amount
  drawn per transfer, one sender so the nonce chain has to survive): the fees
  collected equal the coinbase plus the reserve and burn slices; the supply minted is
  the coinbase written, the miner's immature queue grows by it, every recipient gains
  its amount and the sender is debited once; the root and the windowed fields the
  validator primes are the rule (`parent view + this header`, truncated); a second
  block sits on the state the validator produced; and one base unit of extra subsidy
  is still refused, which is what keeps the other four from passing on a validator
  that stopped checking. The review's own method section named the absence of this
  test and said C-01/C-02 were the argument for writing it. It also records the limit
  the file cannot cross: a field no leaf commits and no body path reads is invisible
  from outside, which is why the builder's `proof_counts` omission (C-02) was latent
  rather than live -- measured by removing the priming call and watching every
  property pass.

### Not in this release

`protocol/verification.verify_win_proof`'s nine-way split (P-03) is untouched: it
is a 58-branch refactor of the function that decides whether a game pays a block
reward, the review's own ordering puts it after the coverage gate, and doing it in
the same commit as the gate would leave nobody able to tell which of the two broke.

The light client still has no upper bound on a header timestamp — option (b) of
C-05, and `I-05` of the 2026-12-03 review. 0.74.0 takes option (a) and states the
trust model instead: adding the check changes what a light client accepts, which
is a rule change for a later release, not a review response.

## [0.73.0] - 2026-12-08

A premine-free chain can now start itself. This is a consensus change: it alters
which blocks are valid at the top of the bootstrap window, so it ships as its own
version, and it is a **coordinated upgrade** -- nodes on 0.72.0 compute a
different `rules_hash`, so they refuse the regenerated genesis document and each
other rather than forking at the window's edge. Every genesis document has been
regenerated and re-pinned (mainnet `4dbbfd2f…`, testnet `c32caa5a…`, devnet
`abef67ac…`); mainnet still allocates nothing.

### Fixed

- **The bootstrap window now reaches the first spendable coinbase (GA-12-01).**
  `bootstrap_end_height` was the end of the first realizable matchable epoch --
  height 79 on mainnet -- while the first coinbase a chain mints (credited at
  height 1) only becomes spendable at `1 + coinbase_maturity`, which is 101 there.
  Blocks 80-100 therefore owed three proofs at a height where no account could pay
  the fee of the `register`/`availability`/`reveal` transactions that build a
  roster, and the onboarding reserve could not help, because it only ever receives
  a slice of fees already paid. A network whose genesis allocates nothing -- and
  mainnet allocates nothing -- stopped 21 blocks short of its own first coin, so
  "every coin is a mined subsidy" had no launch path
  (`docs/audits/GOAL_ALIGNMENT_12_8_26.md` §2). The window is now
  `max(epoch bound, coinbase_maturity + 1)` when the new `bootstrap_covers_maturity`
  parameter is set, which is the mainnet default: heights 1-101 mint the subsidy
  prooflessly (5,050 ZQWX rather than 3,950), the coin from height 1 is spendable
  at 101, and the first `register` lands in block 102 as a one-transaction
  heartbeat. Testnet and devnet set the parameter to `False` -- both fund the
  public faucet at genesis, so a fee is payable from height 0 and both deploy
  stacks hand over at the first matchable epoch -- and a regression test fails if
  any network with an empty genesis allocation sets it aside
  (`tests/unit/test_coldstart.py`, audit probe
  `docs/audits/probes/coldstart_after_fix.py`).

## [0.72.0] - 2026-12-08

Two findings from the 2026-12-08 logic/consensus audit
(`docs/audits/BUG_REPORT_12_8_26.md`): a clock-witness quorum anyone could buy,
and a slash that took the native coinbase but left the token one to vest.
Consensus rules change for both, so this is a coordinated upgrade: blocks that
relied on a mid-epoch witness registration, or on a slashed seat's
`immature_assets` queue, no longer validate.

### Fixed

- **A witness seat must predate the epoch it signs for (H-06).**
  `State.active_witnesses` counted every standing registration for every epoch,
  and `register_witness` costs one `min_fee` with no bond, no win and no history.
  A claimant could therefore buy the quorum that certified its own
  `time_forfeit` win -- one fee per puppet against the 10% subsidy slice the
  settling block pays the witnesses -- and the claim path accepted it because
  nothing looked at *when* the seat was bought. The set now counts a
  registration only if `registered_at_height < epoch_start_height(epoch)`, which
  is already derivable from the params and needs no new field in the rules hash;
  roster members qualify by construction, because the roster is the epoch's
  opening snapshot. Genesis-state registrations count from epoch 0.
- **Clock evidence is verified against the witness set, not against every key
  (H-06).** `ProofContext.public_keys` -- the wider map that certifies the
  players' seat and result signatures -- was also what `verify_win_proof` used
  for `clock_evidence` and move evidence, so a key with no witness standing at
  all still verified a flag receipt on the proof path. `ProofContext` now
  carries `witnesses` separately (the chain passes the age-gated set; a light
  client that knows only the roster keeps the old fallback).
- **The witness slice pays only seats that could witness the epoch (H-06).**
  `witness_forfeit_payouts` paid every address a claim named, so the block a
  forged claim settled reimbursed the seat bought to forge it. Payouts are now
  intersected with the proof epoch's witness set.
- **A slash forfeits the token coinbase too (M-08).** `apply_slash`
  (clock-witness equivocation) and `apply_equivocation` (finality) emptied
  `Account.immature` and `Account.coinbase_queue` and stopped, leaving
  `Account.immature_assets` and `Account.asset_coinbase_queue` intact: the seat
  kept every unit of a variant-token reward and `release_matured` handed it over
  as spendable, transferable tokens while it served its `ban_blocks` sentence.
  Both appliers now call `chain/slashing.py:forfeit_pending_rewards`, which
  empties both ledgers, and the burn is recorded in the new
  `State.burned_assets` (the token half of `State.burned`, snapshot-persisted,
  not a leaf of `state_root`).

### Changed

- `State.burned_assets` joins `State.minted_assets` in snapshots, is validated
  on construction and restored from older snapshots as empty.
- The rules above are enforced in one place each: `active_witnesses` for the age
  gate (the claim path, the proof context, the witness payouts and the
  `/v1/status` coverage count all read it), and `chain/slashing.py` for the
  forfeit, so the two appliers cannot drift apart again.
  `docs/design/PROTOCOL.md` §8.4/§10.4 and `docs/design/NO_BOND.md` §3/§5 state
  both rules.
- Regression tests: `test_poc_audit_12_8.py` (a puppet registered inside the
  match's own epoch is refused, the same bundle settles once the seat predates
  it, and the proof context carries the gated set), `test_chain_block.py`
  (ineligible witnesses are not paid), `test_chain_timeout.py` and
  `test_chain_finality.py` (both coinbase ledgers forfeited, nothing vests during
  the ban), `test_chain_tx.py` (a registration counts from the next epoch).

## [0.71.0] - 2026-12-08

The node stops replaying epoch boundaries it has already judged. A status poll
asked for the latest finality checkpoint, and the walk that answers it went back
over every rosterless boundary above the finalized height, replaying each one to
find out it had no roster: 46 replays and 5.4 seconds of CPU per poll on testnet
at height 233, on a timer, with no traffic. The event loop starved, `/v1/status`
timed out, and the supervisor restarted a node whose only work was walking the
same boundaries again.

### Fixed

- **The cold walk reads the epoch record instead of replaying the boundary.**
  `eligible_weights()` starts from the boundary epoch's record and returns
  nothing unless that record is matchable, and the record's roster fields are
  written once when the epoch opens. An unmatched or missing record therefore
  proves the boundary rosterless in every state that contains it, so
  `CheckpointWalker._can_have_roster()` settles it from the tip's copy of the
  record -- one dict lookup per epoch rather than one replay per epoch. This is
  the part that survives a restart, when the caches are empty.
- **The settled boundary is remembered across polls.** `_settle()` memoises the
  boundary the walk last settled on, keyed by `(height, block_hash)`. A tip that
  moves inside an epoch does not move the boundary, so the replay behind the
  answer is not made again; a reorg replaces the block and with it the key, so a
  checkpoint from the abandoned branch is never served.

### Changed

- On a 250-block chain with 50 boundaries and rosters only through epoch 4, a
  cold walk drops from 46 replays / 7078 ms to 1 replay / 33 ms, and the walks
  that follow a new tip drop from 1 replay each to none. No consensus rule, wire
  format or state root changes; the fix is confined to `src/sccp/node/finality.py`.

### Tests

- `test_chain_finality.py` gains a rosterless-stretch test (the first walk
  replays exactly the settled boundary, later blocks replay nothing), a
  matchable-boundary test (replayed once, then remembered) and an
  unmatched-epochs test (nothing replayed, nothing repeated). Removing the memo
  fails the new test.

## [0.70.0] - 2026-12-08

Block fees can now be burned. A configurable slice of each block's fees is
destroyed instead of paid to the miner, running alongside the onboarding reserve
so a network can fund onboarding and remove fees from supply at the same time.

### Added

- **Fee burn.** `fee_burn_bps` of each block's fees is destroyed rather than paid
  to the miner: the slice is credited to no account, so it leaves circulating
  supply and is recorded in `State.burned` (the counter slashing already
  maintains). It runs alongside the onboarding reserve, so testnet and mainnet
  route 10% of each block's fees to the reserve and 10% to the burn, leaving the
  miner the remaining 80% plus the subsidy; like the reserve it never mints.
  `fee_burn_height` pins activation on a live chain, and
  `onboarding_rebate_bps + fee_burn_bps` may not exceed 10000.

### Changed

- Testnet and mainnet enable `fee_burn_bps=1000`; devnet leaves it off so
  existing fixtures stay stable. The rules hash and every network's genesis pin
  move.

### Tests

- `test_recovery_controls.py` gains fee-burn cases (the slice is burned, the
  reserve is still funded, and the coinbase nets both slices);
  `test_deploy_bootstrap.py` follows the new coinbase. The genesis files are
  regenerated.

## [0.69.0] - 2026-12-08

Recovery controls so a chain whose miners all leave can be re-bootstrapped with
no premine and no faucet. Three levers work together: difficulty now notices a
starved proof supply, the onboarding windows widen so a newcomer can still commit
and reveal across a stall, and a slice of fees funds a protocol-owned reserve
that pays a newcomer's first registration and availability fees. None of it
mints -- the reserve only recycles fees already paid.

### Added

- **Proof-aware retarget.** `next_difficulty` takes the window's settled proof
  counts and, when a full window settled fewer proofs than a single block owes,
  walks `wins_required` down toward `k_min` even at target cadence. A
  heartbeat-paced chain -- one that stays "on schedule" precisely because nobody
  is proving -- now loosens instead of freezing. Gated by
  `proof_starvation_retarget` (on for testnet and mainnet, off for devnet).
- **Onboarding reserve.** `onboarding_rebate_bps` of each block's fees is routed
  to a deterministic, protocol-owned account at `onboarding_reserve_address()`,
  which pays a zero-balance account's first `register`/`availability`/`reveal`
  fees. A funded account always pays its own fee, so the reserve cannot be
  drained; the address is a well-formed blob no one holds a key for, so it is an
  escrow rather than a wallet. `onboarding_rebate_height` pins activation on a
  live chain.
- **`BlockHeader.proofs_settled`.** The header carries the proofs a block
  settled, validated against `len(block.proofs)`, so a light client replays the
  proof-aware retarget from headers alone.
- `State.proof_counts` (snapshot-persisted, not a `state_root` leaf) and
  `docs/operations/REBOOTSTRAP.md`.

### Changed

- **Wider onboarding windows.** `availability` may target
  `[current+lead, current+lead+grace]` (`availability_grace_epochs`), and
  `reveal` is valid in any epoch before its target rather than exactly `E-1`, so
  a stall cannot void a commitment.
- Testnet and mainnet enable `availability_grace_epochs=2`,
  `proof_starvation_retarget=True` and `onboarding_rebate_bps=1000`; devnet
  leaves them off so existing fixtures stay stable. The rules hash and every
  network's genesis pin move.

### Tests

- `test_recovery_controls.py` covers the relaxed windows and the reserve (a real
  block's coinbase/state split, and that a funded account still pays its own
  fee); `test_chain_difficulty.py` gains the proof-starvation cases;
  `test_deploy_bootstrap.py` and `test_light.py` follow the new coinbase and the
  header field; the OpenAPI fixture and the genesis files are regenerated.

## [0.68.0] - 2026-12-07

The chain with nothing to premine and nothing to bond. Two structural deletions
land together: mainnet genesis mints no coin, and the bond/lease layer is gone
rather than left inert. The bond machinery was also the root of the testnet
stall -- a fixed-seat miner registered once and let its lease lapse, the epoch
roster came up empty, every round settled a draw while `/v1/status` still
reported the miners alive -- so deleting it is the fix, not a cosmetic
simplification.

### Removed

- **The mainnet premine.** `genesis/mainnet.json` now mints nothing:
  `scripts/make_genesis.py` no longer injects funding allocations and
  `genesis/mainnet-premine.json` is deleted. Testnet and devnet faucet grants
  stay as test fixtures. The rules hash and every network's genesis pin move.
- **Bonds and leases.** Config drops `min_bond`, `min_timeout_bond`,
  `clock_witness_bond` and `registration_epochs`; `Account` drops `bonded`,
  `unbonding_height` and `registered_until_epoch`; `WitnessRecord` drops `bond`
  and `until_epoch`; `TimeoutClaimRecord` drops `bond` and `slashed`.
- **Bond transactions and rules.** `withdraw_bond`, `unregister` and
  `unregister_witness` are gone, and so are the stall slash, the bond-weighted
  finality fallback and `TxFailure.BOND`.
- **Bond CLI and tooling.** `sccp miner renew`, `sccp witness unregister`,
  `sccp witness withdraw` and every `--bond` flag are removed; the keeper's
  bond top-up logic is gone with them.

### Changed

- **Registration is standing.** `register` and `register_witness` are fee-only
  and never expire, so a seat cannot lapse into unplayability. The keeper is now
  a registration keeper: it re-posts a *missing* `register`/`register_witness`
  and nothing renews or lapses.
- **Equivocation punishes without a bond.** A double-signed block still burns the
  unvested coinbase, resets the seat's weight and bans it for `ban_blocks`
  (`unbond_delay` renamed); there is no bond to burn, and a stalled roster is no
  longer slashed.
- **API and web UI.** `AccountView` drops the bond/lease/expiry fields and gains
  `clock_witness`; registered state keys on `public_key !== null` across
  `types.ts`, `playStage`, `tx.buildRegister`, and the `Play`/`AccountView`/
  `Wallet` views.
- **Light client.** `src/sccp/light` needed no code change -- it verifies
  headers and witness proofs and never held a ledger or a bond -- and follows
  the new genesis pin like the full node.
- Regenerated genesis (all networks), the OpenAPI fixture and web vectors so the
  committed artifacts match the bond-free, premine-free tree.

### Tests

- `test_witness.py` rewritten around standing registration; keeper, deploy,
  wallet, state, pq and CLI suites updated; new
  `test_the_committed_mainnet_genesis_has_no_premine`.
- Docs rewritten for the new model: `NO_BOND.md`, `BOOTSTRAP.md`, `PROTOCOL.md`,
  `WHITEPAPER.md`, `THREAT_MODEL.md`, `IMPLEMENTATION_PLAN.md`, `RUNBOOK.md`,
  `CHAIN_STALLED.md`, `BIG_PICTURE.md`, the tutorials and `deploy/README.md`.

## [0.67.0] - 2026-12-07

The seat that was registered and could not play. A miner's seat is two things -- a
lease that `update_registration` renews and a bond that `min_bond` floors -- and the
keeper only ever moved the lease. A bond that a slash carried below the floor (or a
renewal that topped up less than the whole of it) left the seat *registered* and
*unplayable*: the chain refused its `commit_availability` with `bonded < min_bond`,
the epoch roster came up empty, and the relay settled a draw every round while
`/v1/status` reported the miners alive and the keeper renewed their leases forever.
Nothing in the log said why, because `_refuse()` recorded the rejection and never
surfaced it. So the three fixes are: top the bond back up, name the shortfall before
the chain has to, and never swallow the reason again.

### Fixed

- **The keeper tops a bond that fell below `min_bond` back to the floor.**
  `deploy/keep_testnet_seats.py` adds `miner_bond_shortfall()`; `renewal_payload()`
  attaches a `bond` top-up to the miner's `update_registration`, which on chain moves
  `balance` into `bonded` (`chain/tx.py`). A registered-but-under-bonded seat is
  renewed even when its lease is healthy, and `extend_epochs` is dropped from a
  bond-only top-up so a healthy lease is not re-armed -- and re-fee'd -- every round
  until the bond catches up.
- **The miner refuses an under-bonded seat with the shortfall, before submitting.**
  `src/sccp/miner/epoch_pipeline.py` reads the account's `bonded` in the preflight
  and raises naming both the current bond and `min_bond`, instead of propagating an
  opaque rejection from the node later.
- **A refusal is logged the first time its reason appears.**
  `src/sccp/miner/engine_miner.py` gives the loop a logger and emits
  `miner refused: <reason>` once per distinct reason, so a frozen seat that looks
  healthy from the outside leaves a line that says why.

## [0.66.0] - 2026-12-06

The walk the node paid for and never used. `latest_finality_checkpoint` looks back
from the tip for the newest epoch boundary a bonded roster can attest, and a
boundary below the resident state window has to be replayed out of the nearest
snapshot before it can be read. On the hosted testnet -- a boundary every five
blocks, a snapshot every two hundred -- no boundary has a roster yet, so the walk
reaches genesis, costs 5.9 seconds of CPU, and returns `None`: the miner asks
again one second later and pays for it again. The node saturated a core on two
requests a minute of external traffic, starved its event loop, missed its health
check, and was restarted into replaying the chain it had just walked. The answer
is a property of the branch and of nothing else, so it is now remembered.

### Fixed

- **The finality walk runs once per tip, not once per poll.**
  `src/sccp/node/finality.py` adds `CheckpointWalker`, which keeps its answer
  keyed by `(tip_hash, finalized_height)`: a new block or a reorg changes the
  key, nothing else does. `NodeService.latest_finality_checkpoint` delegates to
  it, and `GET /v1/finality` -- which walks the same boundaries through
  `finality_view` -- gets the same relief without a route change.
- **A boundary known to have no roster is never replayed twice.** The walker
  remembers boundaries it has judged by `(height, block_hash)`; the block hash is
  what keeps a reorg from inheriting a judgement about the block it replaced.
  `ROSTERLESS_LIMIT` (4,096) caps the note, which is dropped wholesale and
  refilled rather than grown into a second index of the ledger: it is a cache, so
  losing it costs one replay and no correctness.
- **The cost is measured at the shipped testnet shape** (`epoch_length=5`,
  `snapshot_interval=200`, `genesis/testnet.json`, 233 blocks): 5.9s of CPU and
  46 `state_of` replays on the first poll, 0ms and no replays on every repeat
  poll, one replay for each boundary the tip adds, and 0ms of CPU for a minute of
  polling at 1 Hz.

### Changed

- **The walk moved out of `NodeService`.** The walk and its two caches are a
  `CheckpointWalker` in `src/sccp/node/finality.py`, which is the extraction
  `tests/architecture/test_size_budgets.py` asks for rather than another budget
  negotiation: `src/sccp/node/service.py` ends six lines shorter than before the
  fix instead of sixty lines longer, and `NodeService` one method smaller.

### Tests

- `test_a_walk_over_rosterless_boundaries_is_not_repeated_on_every_poll` builds a
  chain whose boundaries have no roster and asserts the first poll replays
  `[19, 14, 9, 4]`, the second replays nothing, and five blocks later only `[24]`
  is replayed -- counting both the `state_of` calls and the entries into the walk.
- `test_a_new_block_invalidates_the_cached_checkpoint` asserts the cached answer
  still matches a node that has never walked the chain, after a new block.
- `test_a_poll_that_builds_nothing_does_not_walk_finality_again` pins the miner's
  side of it: three polls that build nothing walk once. Each test fails with its
  cache removed.

### Notes

- **No consensus change.** The checkpoint, the eligibility rule it is judged
  against and the attestations over it are untouched; only how often the node
  recomputes them changed. `rules_hash`, the genesis hashes and every historical
  block are unchanged.
- **A poll that adds a block still pays one replay.** Judging a boundary that is
  new to the node is the actual work; the fix removes the repetition, not the
  reading.

## [0.65.0] - 2026-12-06

The escrow ledger now forgets. A claimed or refunded hash lock used to be a
permanent leaf in `state_root`, every snapshot and every light-client state proof,
so an HTLC cost the chain a leaf forever even after it settled. Closed records are
now reclaimed once they are buried `HTLC_CLOSE_RETENTION_BLOCKS` (1,000) blocks,
which bounds the closed-record leaves by that window instead of by every lock ever
made (audit L-04, the second half).

### Changed

- **A closed hash lock leaves the ledger after a burial depth.** `tx.py` exports
  `HTLC_CLOSE_RETENTION_BLOCKS = 1_000`; `State.reclaim_closed_htlcs` deletes a
  `CLAIMED`/`REFUNDED` record once `closed_at_height + 1,000 <= height`, and
  `apply_block_body` runs the sweep before the block's transactions. The rule reads
  only the record and the block height, so the delete height is deterministic and
  every node commits the same `state_root`. A `LOCKED` record has no closing height
  and is never reclaimed. The window is the swap deadline's horizon: about eight
  hours on the 30-second testnet and seven days on the 600-second mainnet, far
  beyond `reorg_depth` (10) and the closing block the bridge reads.
- **This is a consensus change applied from genesis.** Testnet and devnet are
  redeployed for this release and mainnet has not launched, so no existing history
  was validated with the records still present. A live chain would need an
  activation height (the `balance_invariant_height` shape) instead.
- **The `htlc` API says what it now means.** `GET /v1/htlcs/{htlc_id}` returns 404
  for a record reclaimed after the retention window, and the list route omits it;
  PROTOCOL.md sections 10.2, 11 and 14 and the `HtlcStatus`/`State.htlcs`
  docstrings document the retrieval window.

### Tests

- `test_closed_htlc_records_are_reclaimed_only_once_buried` pins the boundary
  (`closed_at + K - 1` retained, `closed_at + K` gone), both closed statuses, the
  locked-record exemption, the cold-rebuild equality of `state_root`, and the
  zero-window guard.
- `test_a_closed_htlc_leaves_the_ledger_once_it_is_buried` drives a real
  lock-then-claim through `apply_block_body` and asserts the record is present one
  block before the burial height and gone at it.

## [0.64.1] - 2026-12-06

The proof the pool could not carry. A `time_forfeit` proof that names a timeout
claim is also that claim's finalisation, and a claim finalises only in a block
*after* its dispute deadline -- a window that opens when the claim is opened and
has nothing to do with the proof's epoch. The pool checked the epoch window and
nothing else, so it kept offering a proof that every block refused. A refused
*transaction* is dropped from the body and retried (H-02); a refused proof has
no fee and no txid to drop, so every builder raised on every poll and the testnet
stopped at height 174.

### Fixed

- **A `time_forfeit` proof waits for its claim's dispute window before the pool
  offers it.** `chain/mempool.py` gains `_waiting_for_its_claim`, and
  `select_proofs` skips a proof whose claim is still open with
  `height <= deadline_height`. The predicate reads the pool's projection, so a
  claim opened by a pending transaction is seen as well. Admission is unchanged
  -- the proof is valid, only early -- and the proof is *deferred, not dropped*:
  it stays in the pool across re-basing and the first block past the deadline may
  settle it.
- **The regression test rebuilds the stall at the pool.**
  `tests/unit/test_chain_timeout.py::test_a_time_forfeit_proof_waits_for_its_claims_dispute_window`
  opens a real claim, builds the `time_forfeit` proof that claim finalises,
  asserts `finalise_claim` refuses it at `deadline_height`, and asserts the pool
  offers it only from `deadline_height + 1`;
  `test_a_proof_waiting_for_its_claim_stays_in_the_pool` pins the deferral across
  `Mempool.reset`.

### Notes

- **No consensus change.** The rule was always in 10.4 and in
  `block.py: _apply_proof`; what changed is that the pool now models it, so
  `rules_hash`, genesis hashes and every historical block are unchanged and a
  0.64.0 node and a 0.64.1 node agree on every block either can produce.
- **A deferred proof cannot hold the pool forever.** The entry leaves when the
  epoch's claim window closes (`reset` drops it with the other stale proofs) or
  when a block past the deadline settles it.
- **The specification.** `PROTOCOL.md` 10 says what the pool does with such a
  proof, and why it defers one instead of hiding it.

## [0.64.0] - 2026-12-05

The pool's arithmetic, its ranking and the order of two calls. The four code
findings in `docs/audits/BUG_REPORT_12_5_26.md` share one shape -- a boundary one
component checks and another relies on -- and two of them are the same mistake seen
from opposite ends: a value taken, or a queue dropped, before the check that was
supposed to decide. A new pool now locks its first `MINIMUM_LIQUIDITY` shares so
its creator cannot set the price of everyone else's deposit, the builder prices a
body before sealing it instead of trusting the pool's marginal price, eviction
became a decision committed after the newcomer is validated, and the ranking
became the fee a builder reads rather than a per-byte proxy that evicted the
largest transactions first.

### Fixed

- **H-01: a pool's first deposit can no longer set the price of the next one.**
  `chain/dex.py` gains `MINIMUM_LIQUIDITY = 1_000`, `locks_minimum_liquidity`,
  `creator_shares` and `deposit_amounts`. `chain/tx.py` refuses a `create_pool`
  whose `initial_shares` is at or below the floor, credits the creator
  `initial_shares(...) - MINIMUM_LIQUIDITY` and leaves the remainder in
  `total_shares` owned by nobody, so a later depositor's one-share mintage is a
  claim on a pool that holds at least the floor. `_apply_add_liquidity` now debits
  only `deposit_amounts(...)` -- what the minted shares are worth -- instead of
  both amounts, so a lopsided deposit keeps its change rather than donating it.
  `add_liquidity` gains an optional `min_shares` (the depositor's own bound, the
  shape `min_amount_out` has for a swap; `sccp dex add-liquidity --min-shares`,
  and the wallet fills it with the mint its quote promised). The `Pool` invariant
  is now "attributed shares at most `total_shares`", which the locked remainder
  requires.
- **H-02: a body the pool selects and the block refuses no longer halts mining.**
  `BlockValidationError` carries the `txid` of the body transaction that failed,
  and `block.py: apply_block_body` threads it through. `BlockBuilder.build` now
  runs the real `apply_block_body` on a scratch state before sealing
  (`_priced_body`); when the chain names a transaction, the builder drops it from
  the pool and selects again, bounded by `pending_transaction_count + 1`, and
  raises `ChainError` only when the bound is reached. A swap's proceeds in the
  pool are therefore provisional, which is what they always were, but a miner no
  longer rebuilds the same invalid body on every poll.
- **M-03: eviction is committed after validation, not before it.** `_evict_for`
  became the pure `_evictable`, which returns the victim txids and mutates
  nothing; `add_transaction` validates the newcomer against a projection rebuilt
  without those victims and drops them only once it passes. A transaction refused
  for its signature, its balance or its size leaves `transactions`,
  `transaction_bytes` and the projection exactly as it found them, and the "mempool
  is full" error now reports the pool as it stands instead of one it just emptied.
- **I-05: the eviction ranking is the fee a builder reads.** The per-byte proxy
  became `(queue's lowest fee, then newest arrival, then txid)`. With flat fees the
  old ranking degenerated to `1 / size` and evicted the largest pending
  transactions first -- pool creations, registrations, multi-asset transfers --
  which are exactly what a builder wants to include.

### Notes

- **H-01 changes what transactions the chain accepts.** `MINIMUM_LIQUIDITY` is a
  module constant, not a `NetworkParams` field, so `rules_hash` and every genesis
  hash are unchanged: a 0.63.1 node and a 0.64.0 node agree on genesis and on every
  historical block, and disagree only about a `create_pool` below the floor, an
  `add_liquidity` below its `min_shares`, and what a deposit is charged. Nodes have
  to be upgraded together before one creates a pool or deposits; a mixed network
  would split on the first such transaction. Moving the floor into `NetworkParams`
  is what would make that visible at `rules_hash` -- and is the change that
  invalidates every genesis hash -- so it is left for the activation-height
  mechanism rather than smuggled into a bug-fix release.
- **Genesis pools are exempt from the floor.** Their deposit is committed by the
  genesis hash, so re-pricing it would change every network's identity for a rule
  that only bounds what a *later* depositor is charged -- and `_apply_add_liquidity`
  prices those exactly, for genesis-seeded pools too. `_apply_genesis_pool` only
  refuses a pool that mints nothing, and credits its creator every share it mints.
- **`add_liquidity`'s payload gained an optional `min_shares`.** An omitted key
  means zero, so every payload written before this release stays valid; the wallet
  now always sends it, which changes those transactions' txids, not their meaning.
- **L-04, the specification.** `PROTOCOL.md` no longer promises what the code does
  not deliver: 10.1 says what admission adds to the checklist and that the pool is a
  ranking heuristic rather than a price, 10.6 records the locked floor, the exact
  charge and `min_shares` (and why genesis pools are exempt), 10.7 says the builder
  computes the auction as well as the validator, and 14 records the eviction ranking
  and its atomicity.
- **The tests.** `tests/unit/test_dex.py` grows the first-depositor ladder (the
  attacker's net gain, the victim's shares, a proportional deposit at a skewed
  price, a deposit that would mint zero) and `test_wallet_dex.py` follows the
  locked floor through the builder. `tests/unit/test_chain_mempool.py` pins the
  ranking, the queue's cheapest transaction standing for all of it, the newest-first
  tie-break, and an admission refused for signature, balance or size leaving the
  pool byte-for-byte unchanged. `tests/unit/test_block_builder.py::
  test_a_body_the_chain_refuses_is_priced_before_it_is_sealed` builds a block over a
  swap and the transaction spending its proceeds and asserts the second is dropped
  and the chain still advances.



## [0.63.1] - 2026-12-05

The mid-epoch-slash guard. A checkpoint's roster is a snapshot taken when the
epoch opens, and `block.py` takes it from the parent state *before* the
boundary block's body runs -- so a `slash_equivocation` inside that body bans a
seat the fresh roster still names, and the checkpoint goes on carrying a member
who now carries no weight. `verify_attestations` checked roster membership and
then summed `eligible_weights(checkpoint.state, ...)`, indexing that table
without a guard: one genuine signature from the slashed seat raised `KeyError`
out of the verifier, so a boundary block holding that vote failed connection
with a traceback instead of a refusal.

### Fixed

- **A roster member with no weight is refused, not dereferenced.**
  `chain/finality.py` raises `FinalityError("<signer> is on the checkpoint
  roster but carries no weight there")` after the membership check and before
  the weight sum, and the docstring lists the case with the others. The
  distinction the guard preserves is the one that makes it safe: an invalid
  signature or an off-roster signer is refused too, but a roster member whose
  weight has gone is the only one where the *set* can still close -- the honest
  seats carry the checkpoint without it, which is what the same test asserts.
- **A regression test that rebuilds the divergence.**
  `tests/unit/test_chain_finality.py::test_a_seat_slashed_at_the_checkpoint_cannot_attest_it`
  takes checkpoint 3's state, applies a `slash_equivocation` built from two real
  signed attestations through `validate_transaction`/`apply_transaction`, and
  asserts the seat is still in `state.epochs[3].roster` while absent from
  `eligible_weights`. With the guard removed the test fails with the original
  `KeyError`; with it, the slashed attestation raises `FinalityError` and the
  honest-only set still meets threshold at `total_weight == 1`.

### Notes

- No consensus rule, `rules_hash`, genesis, hash domain or wire-format change.
  A 0.63.0 node and a 0.63.1 node accept and reject the same blocks; the older
  one dies on the way to the same verdict, which is why this is a patch and not
  a relaunch.
- The guard is unreachable from a clean epoch: it needs a seat that is on the
  roster *and* already banned at the checkpoint height, which only the
  open-then-apply ordering of a boundary block produces.

## [0.63.0] - 2026-12-05

The beacon-only pairing release. Pairing has one rule again: the epoch beacon
scores the roster, neighbours are paired from the front while quota remains, and
nothing else moves a pair. The opponent-cooldown window -- a roster field that
made `pair()` swap a recent opponent out whenever another candidate existed --
is gone, together with the `MinerStats.last_opponent_epoch` counters and the
snapshot map that fed it. A rematch the beacon draws is played and settled like
any other game; the bond, not a consensus window, is what prices a pair that
plays itself.

### Removed

- **`opponent_cooldown` (consensus).** `protocol/pairing.py` drops `_violates`
  and the seat swap, so `pair()` and `verify_pairing` read only the roster, the
  beacon and the round. `NetworkParams.opponent_cooldown` goes with it (testnet
  and devnet `0`, mainnet `4`), as does
  `roster_recency_height`/`roster_recency_active`, the gate that decided when a
  chain started filling the window.
- **The cooldown's chain state.** `RosterEntry.recent_opponents` and
  `RosterMember.recent_opponents` are removed from the protocol models,
  `MinerStats.last_opponent_epoch` and `State.recent_opponents()` from
  `chain/state.py`, the write in `chain/block.py`'s proof applier, the roster
  fill in `State.open_epoch`, the snapshot emit/load of the counter map, and the
  plumb-through in `miner/matchmaker.py`, `miner/epoch_follower.py`,
  `devnet.py`, `scripts/play_miner.py` and `tests/conftest.py`.
- **The cooldown's tests.** `tests/unit/test_chain_cooldown.py` is deleted, and
  the cooldown cases in `test_pairing.py`, `test_verification.py`,
  `test_chain_state.py`, `test_chain_mempool.py`, `test_config.py`,
  `test_epoch_follower.py` and `test_block_builder.py` go with the rule.

### Changed

- **Genesis is regenerated (consensus).** A rules-hash change moves every
  genesis header, so `genesis/{devnet,testnet,mainnet}.json` and the pinned
  `NetworkParams.genesis_hash` values are rewritten: devnet
  `3f32439901b85b6e…`, testnet `702d2244c93bde19…`, mainnet `8e32aef463c65fc8…`.
  `scripts/make_genesis.py --check` agrees, and `docs/setup/RUN_A_DEVNET.md` and
  `docs/design/BOOTSTRAP.md` quote the new hashes.
- **`tests/fixtures/openapi.json` and `src/web/src/types.ts`.** The roster view
  no longer carries `recent_opponents`, so the fixture is regenerated and
  `RosterMemberView` drops the optional field.
- **The design docs say why.** `PROTOCOL.md` 7, 11 and 12.2, `WHITEPAPER.md`
  2.2, 10.1, 10.4, 10.5, 12.3, 12.4, 16.2 and 16.3, `THREAT_MODEL.md` (the
  sybil, rematch and relay rows), `ECONOMICS.md` and `README.md` 3.3, 6 and 7
  restate pairing as the beacon's alone and price rematches with the bond.

### Notes

- **This is a consensus break.** A 0.62 node computes a different `rules_hash`
  and a different genesis, so it will not connect to a chain started by this
  tree. Relaunch devnet and testnet stacks; no migration exists or is needed,
  because no public chain carries value yet.
- **The faucet cooldown is untouched.** `node/faucet.py`'s per-address grant
  window and per-client quota are a different mechanism and stay as they are.
- **`play_miner --on-chain` may seat the same opponent twice.** The demo used to
  rotate its three opponents; with the window gone the beacon decides, and
  `tests/unit/test_play_miner.py` asserts two distinct games instead of two
  distinct winners.

## [0.62.0] - 2026-12-04

The seat-lease release. Every seat on this chain is a lease -- a miner's
`registered_until_epoch`, a clock witness's `until_epoch` -- and the deployed
stack treated neither as one. Nothing renewed a lease before it lapsed, so a
stack served for `registration_epochs` and its witness set then emptied; and a
witness seat had no exit at all, because `unregister` needs the miner lease a
witness-only account never holds, so the bond behind a lapsed or unwanted seat
was locked for good. Both halves are closed: `unregister_witness` releases a
seat, and `deploy/keep_testnet_seats.py` renews one.

### Added

- **`unregister_witness` (consensus).** `TxType.UNREGISTER_WITNESS` takes
  `{public_key}`, ends the clock-witness seat and starts `unbond_delay` at
  `height + unbond_delay`; `withdraw_bond` then pays the bond back and clears
  the `WitnessRecord`. The seat keeps signing for the rest of the current epoch
  and leaves `active_witnesses` at the boundary, so ending one never changes the
  quorum a checkpoint in flight is settled against, and the record survives the
  delay so `slash_evidence` for an earlier fault still lands. A registered miner
  is refused -- its bond and its lease are one pot and `unregister` is the exit
  for that -- which also keeps two unbonding paths off one `unbonding_height`.
- **`sccp witness unregister` and `sccp witness withdraw`.** The first prints
  the bond, the network's `unbond_delay` and the height the bond unlocks at; the
  second needs exactly that height, so one release a witness could never leave
  is two commands an operator runs. Both take `--node`/`--network`, both have a
  `--json` form, and `build_unregister_witness`/`build_withdraw_bond` are the
  wallet-layer entry points behind them.
- **`/v1/accounts/{address}` reports the seat.** `witness_bond`,
  `witness_until_epoch` and `unbonding_height` join the miner-registration
  fields, so a tool -- a keeper, a dashboard -- can decide about a lease from the
  public API instead of a chain of its own. `tests/fixtures/openapi.json` is
  regenerated.
- **`deploy/keep_testnet_seats.py`, run by the `keeper` compose service.** Every
  `--poll-seconds` (30) it reads each fixed seat's lease from the node and, once
  the seat is within `--lead-epochs` (5) of the end, signs the renewal:
  `update_registration` with `extend_epochs` for a miner, `register_witness` for
  a witness, both carrying the bond the seat already holds, so the cost is one
  fee and no bond movement. It uses the node's HTTP API only, mounts the stack
  volume read-only, prints one line per renewal and one per failed seat, and
  waits out a 503 rather than exiting: a keeper that gives up is the lapse it
  exists to prevent. Compose starts it after `bootstrap` with
  `restart: unless-stopped`.

### Changed

- **A witness-only account can withdraw its bond.** `build_withdraw_bond` used
  to require a miner registration. It now accepts any bonded account whose
  `unbonding_height` has passed -- the state `unregister_witness` leaves behind
  -- and refuses a slashed-to-zero balance instead of signing a transfer of
  nothing.

### Notes

- **Upgrade a stack before releasing a seat on it.** A pre-0.62 node refuses a
  block carrying `unregister_witness`, and a pre-0.62 wallet cannot build one.
  The keeper is independent of that: it signs `register_witness` and
  `update_registration`, which every node accepts, so it can be pointed at a
  chain whose nodes have not been upgraded yet.
- **A renewal tops a slashed witness back up.** The witness renewal posts
  `max(clock_witness_bond, carried bond)`, so a seat slashed below the floor is
  restored to it by the next renewal; a miner renewal moves no bond at all.
- **Retiring a seat means deleting its key.** The keeper skips any account with
  `unbonding_height` set, because an exit is an operator's decision and a renewal
  would undo it. `unregister*` the seat first, then remove its keyfile from the
  stack key directory, or the keeper will keep the other seats alive around it.
- Tests: `test_chain_tx.py::test_unregister_witness_releases_a_witness_only_bond`
  (seat ended, delay started, bond withdrawn),
  `test_chain_tx.py::test_unregister_witness_refuses_a_miner_a_second_unbonding_and_nothing_to_release`,
  `test_chain_tx.py::test_releasing_a_witness_bond_needs_the_fee_and_a_bond`,
  `test_witness.py::test_witness_withdraw_refuses_a_seat_that_is_not_unbonding`,
  `test_api.py::test_account_view_reports_the_clock_witness_seat`, and the ten in
  `test_deploy_keeper.py`, among them
  `test_the_keeper_renews_a_due_seat_through_the_node_api` against a real
  in-process node.

## [0.61.0] - 2026-12-04

The testnet recovery release. It undoes the change that stopped games from
settling on the public chain, and makes the apps immune to the dependency skew
that broke CI on the same commit.

### Fixed

- **The write-transport cap on `/v1/tx` follows `max_tx_bytes` again.** The audit
  release pinned every write route to a fixed 32 KiB, but a hybrid-signed claim
  runs to tens of KiB and the shipped networks allow `max_tx_bytes` of 128 KiB.
  Every such transaction was refused with `413 Content Too Large` before the
  mempool saw it, so no timeout claim or settlement could land: the node kept
  accepting (small) transfers while no game ever settled and the chain idled at
  one height. `create_app` now raises the `/v1/tx` entry to the network's own
  `max_tx_bytes`, so the transport never refuses a transaction consensus
  accepts; the other routes keep their fixed caps.
- **The node, relay and witness opt out of FastAPI's own OpenTelemetry.** FastAPI
  0.162 wraps every request in native telemetry as soon as an OTel provider is
  installed, and that path calls `opentelemetry._logs.get_logger` with positional
  arguments; `opentelemetry-api` 1.46.0 made them keyword-only, so any request
  entering the hook raised `TypeError` (144 unit tests failed in CI while the
  same commit passed locally on 1.45.2). Every app is now built with
  `telemetry=FASTAPI_TELEMETRY_OFF` ([telemetry.py](src/sccp/telemetry.py)),
  which is what the project wants regardless: sccp logs to stdout and
  `/v1/status` and emits no traces, metrics or OTel logs.

## [0.60.0] - 2026-12-04

The `SYSTEM_DESIGN_AUDIT_12_3_26` release. Every finding in that audit is closed
(`docs/audits/SYSTEM_DESIGN_AUDIT_12_3_26.md` §1.1 records which change closed
which), including the last two structural ones: a node keeps a bounded window of
block states instead of one per block forever, and a chain's genesis header now
commits the rule set it was built under.

### Changed

- **State retention is a window (D-01, breaking for embedders).** `StoredBlock.state`
  is optional. `Chain` keeps the tip's last `state_window` (4) states plus genesis
  and reconnects anything older with `Chain.state_of`, which replays through the
  same `connect_block` validation. A reorg beyond the window is a replay, not an
  impossibility; `Mempool` still holds one projection. Code that read
  `stored.state` directly must call `chain.state_of(stored)`.
- **Restart starts at the snapshot (D-06).** `restore_chain` seeds the chain from
  the newest snapshot, replays only the tail, and falls back to a full replay if
  the snapshot cannot produce the next block. `sccp node run --from-scratch`
  skips the cache; `--snapshot-keep N` (default 4) bounds how many full-state
  snapshots the store keeps.
- **The genesis header commits `rules_hash` (D-14, genesis hash change).** A
  digest of every consensus-relevant `NetworkParams` field, so a node on another
  rule set fails at connect instead of at an activation height. `/v1/status`
  publishes it and `sync_from` refuses a peer that disagrees (and one speaking
  another `protocol_version`). **Every shipped genesis hash moved** -- devnet
  `129466283f14381b…`, testnet `72174d30bd5e40a6…`, mainnet `b74624ed8bcc120c…`
  -- so a database written by an earlier build must be recreated; `NetworkParams`
  pins in this tree already name the new ones.
- **The variant registry is a leaf module (D-09).** `sccp.variants` holds
  `VariantRules` and the registry; `sccp.chess.rulesets` registers the board
  factories and is imported lazily on first use. `import sccp.config` no longer
  loads python-chess. `sccp.chess.rulesets` re-exports everything it used to.
- **Wire models moved out of the relay (D-12).** `MatchView` and `ClockBundle` are
  `sccp.protocol.match`; `sccp.miner.matchmaker` re-exports them. The witness no
  longer imports `sccp.miner`.
- **The node supervisor is a library object (D-13).** `sccp.node.run.NodeRuntime`
  starts the replication, discovery and mining workers, serves, and joins them on
  `stop()`; `sccp node run` is argument parsing over it. Operational messages go
  through an injected `notify`, so an embedder keeps its own logging.

### Added

- `tests/architecture`: import contracts (`sccp.config` without chess,
  `sccp.protocol.match` without a web framework, the witness without the miner
  package) and size budgets for `NodeService`/`State` (D-09, D-11, D-12).
- `Chain.state_of`, `Chain.retained_states`, `Chain.seed`, `Storage.iter_stored_blocks`,
  `Storage.save_snapshot(..., state=, keep=)`, `sccp.config.rules_hash`,
  `NodeStatus.rules_hash`, `sccp.node.run`.

## [0.59.0] - 2026-12-03

The cooldown-settles release. `State.open_epoch` fills each roster member's
`recent_opponents` from the counters as of the boundary block, and that block's
own proofs apply *after* the record is built, so an epoch's hint can never name an
opponent inside one epoch of the boundary. `check_proof` then read those counters
again at settlement, where they had moved. A rematch the relay had paired from the
record -- the only pairing `verify_pairing` accepts -- was therefore refused by
the block and by the mempool, and by nothing else: the game was played, both seats
signed, and no block could ever carry the proof, so the reward was lost with
nothing on chain to point at. The same split ran the other way offline, where
`sccp verify proof` accepted a proof every node rejected.

### Changed

- **The cooldown is a pairing rule, not a second settlement rule (consensus).**
  `chain/block.py: check_proof` no longer tests `MinerStats.last_opponent_epoch`
  against the winner's opponent. The window is measured once, on the roster the
  epoch record carries: `pair()` steers away from a listed opponent while another
  candidate exists, `verify_pairing` re-derives exactly that pairing inside
  `verify_win_proof`, and a rematch the round could not avoid settles instead of
  being refused afterwards. Validation and offline verification are now one rule,
  and no proof a relay can pair from `/v1/epochs/{e}` is refused.
- **A cooldown refusal says so.** `verify_win_proof` names the cooldown when the
  roster's window is what moved the round, instead of the generic "matchup is not
  the one this roster and beacon produce".

### Notes

- **Replay is unchanged.** The change only removes a refusal, so every block a
  chain accepted under 0.58 validates under 0.59. What changes is that a *new*
  block may carry a proof a 0.58 node refuses, so a chain with the cooldown on
  (mainnet) moves every node together. Testnet and devnet run
  `opponent_cooldown = 0`, where the rule is inert.
- **What it costs.** The window is one boundary stale, so a pair can meet in
  consecutive epochs and settle both games when the round has no other pairing.
  Those are exactly the games 0.58 refused to settle at all; `PROTOCOL.md` 7 and
  12.2, `WHITEPAPER.md` 10.1/12.4/16.3 and `THREAT_MODEL.md` now say the rule is
  the pairing's, and where its edge is.
- Tests: `test_chain_cooldown.py::test_a_rematch_the_record_cannot_avoid_settles`
  (boundary to block, with a cooldown of 4), `test_chain_mempool.py::
  test_a_cooldown_reads_the_roster_not_the_live_counters`, and
  `test_verification.py::test_a_rematch_the_hint_steers_away_from_names_the_cooldown`.

## [0.58.0] - 2026-12-03

The beacon-only pairing release. Three things left the tree, and they were the
same thing wearing three hats: the registration `endpoint`, the `funder`/`subnet`
/`asn` projection derived from it, and the seat swaps `pair()` made on that
projection. The swaps were the bug. The chain never saw the labels a relay used,
so it recomputed a different matchup and refused the proof, which made the round's
games unsettleable -- and the trigger was ordinary, not adversarial: two honest
miners behind one host share a subnet and an ASN, and a small roster behind one
funding wallet shares a funder, in exactly the minority position a diversity rule
was meant to protect. Pairing is now the beacon plus the cooldown window the epoch
record carries, and the registration carries no network location at all. This is a
consensus change: read the notes before pointing a node at an existing chain.

### Removed

- **The registration `endpoint` (consensus).** `register`, `register_witness` and
  `update_registration` no longer accept the key, `Account` and `WitnessRecord`
  no longer carry the field, and `state_root` no longer covers it. It was stored,
  shape-checked, never dialed and never read by a consensus rule; what it did do
  was publish a permanent, enumerable address for every bonded identity and feed
  the projection below. `sccp miner register --endpoint`, `AccountView`'s field
  in `GET /v1/accounts/{address}` and `sccp chain account`'s display of it are
  gone with it. A node that needs to know where a miner runs reads it from the
  relay config, which is where deployment wiring belongs.
- **`sccp.node.provenance` and `data/asn_table.json`.** The off-chain
  funder/subnet/ASN projection, its ASN table, the `--resolve-endpoints` option
  that resolved hostnames for it and the `/v1/epochs/{e}` roster enrichment it
  produced are all deleted.
- **`RosterEntry.funder`, `.subnet` and `.asn`, and `RosterMember`'s matching
  fields.** `pair()` no longer reads them, so a `RelayConfig` roster that still
  carries them fails validation as an unknown field rather than being silently
  ignored -- which is the point: a relay that thinks it is steering diversity
  should be told it cannot. The `witnesses` map keeps its `endpoint`, because
  that is how a deployment tells its services where to dial, and no consensus
  rule reads it.

### Changed

- **Pairing is the beacon's, plus the cooldown window (consensus).**
  `protocol/pairing.py: _violates` now tests only the recent-opponent window, and
  `tests/unit/test_pairing.py` pins that a round pairs strictly by score and that
  a cooldown clash with no swap available is still accepted. `verify_pairing`
  recomputes exactly what a relay produces from `/v1/epochs/{e}`, because the view
  serves the epoch record and nothing else.
- **`/v1/epochs/{e}` serves the chain's roster.** The node no longer projects
  anything onto it, so the roster a relay pairs from, the roster `verify_pairing`
  recomputes and the roster `apply_block` checks are one object.
- **Genesis documents regenerated (consensus).** Dropping `endpoint` from the
  account leaf changes every state root, so `genesis/{devnet,testnet,mainnet}.json`
  and the hashes pinned in `NetworkParams` are new: devnet
  `93ee38785cfe7c20…`, testnet `4ab29cb0c563727f…`, mainnet `8c880ff49a67ec6a…`.
  A chain built by 0.57 does not replay under 0.58 -- the register transactions in
  its history name a key this release refuses -- so a devnet or testnet is rebuilt
  from genesis rather than migrated.
- **Deployment scripts stop writing it.** `deploy/bootstrap_devnet_stack.py`,
  `deploy/bootstrap_testnet_stack.py`, `deploy/init_testnet_stack.py`,
  `deploy/synthetic_miner_creation.py` and `src/sccp/devnet.py` register without an
  endpoint. `stack.json` and the relay config keep witness endpoints: those are
  how the containers find each other.

### Notes

- **What a relay can no longer do.** Steer a pair away from a same-funder
  opponent, which is the whole point: it could not do so without emitting a
  matchup the chain refuses. An operator that wants the signal can still derive it
  -- a funder is the sender of the first inbound `transfer` -- and publish it, and
  `WHITEPAPER.md` 10.5 describes that division of labour.
- **What it costs.** A split operator can meet itself whenever the beacon draws it
  there, and `opponent_cooldown` is the only rule that pushes back. `ECONOMICS.md`
  no longer claims a heuristic bounds the self-play return.
- Tests: `test_pairing.py::test_a_round_pairs_strictly_by_score`,
  `::test_a_cooldown_clash_is_accepted_when_no_swap_exists`;
  `test_chain_tx.py::test_register_carries_no_network_location` (the payload has
  no key, a legacy payload is refused as `schema`, and the applied account has no
  such attribute), `::test_update_registration_cannot_set_an_endpoint`;
  `test_api.py::test_account_view_for_the_faucet` pins the view's absent field;
  `test_wallet_service.py` and `test_deploy_*` assert the builders no longer emit
  it.

## [0.57.0] - 2026-12-03

The pairing-hint release. `RosterMember.recent_opponents` was documented as an
active soft constraint, read by `pair()`, and never written by anything: the
roster an epoch opened carried the field empty and every later hop passed the
emptiness along. That left the opponent cooldown with one working half -- a block
rejects a rematch the winner's `MinerStats` say happened -- and no pairing hint at
all, so a mainnet relay paired the rematch, played it, and could not settle it.
The chain now derives the window from its own counters, which is what makes a
verifier able to reproduce the pairing. Read the notes before upgrading a relay:
a hint consensus cannot see is worse than no hint.

### Added

- **`NetworkParams.roster_recency_height`** and `roster_recency_active(height)`:
  the height from which an epoch roster carries each miner's recent opponents.
  `None` -- what every chain launched by this tree gets -- means every epoch. It
  follows `balance_invariant_height`, because the field changes which pairings a
  proof may carry: a chain that settled proofs before it existed names the height
  the rule starts at, and its history replays exactly as it validated.
- **`State.recent_opponents(address, epoch)`**: the opponents a miner played
  inside `opponent_cooldown`, as a sorted tuple. It is the one definition of the
  window `chain/block.py: check_proof` enforces, so the hint the relay reads and
  the rejection a block applies cannot drift apart.

### Changed

- **An epoch roster carries the cooldown window (consensus).** `State.open_epoch`
  fills `RosterMember.recent_opponents` from `MinerStats.last_opponent_epoch` for
  every member of a matchable epoch, and `chain/block.py: _proof_context` passes
  it to `verify_pairing`. The field stays outside `roster_root`, so no header,
  no state root and no boundary changes -- what changes is the pairing a proof
  may carry, which is consensus. A relay pairing from `/v1/epochs/{e}` now steers
  a pair away from a rematch and consensus re-derives the same pairing instead of
  refusing it. `src/sccp/devnet.py: _relay_for_epoch` and the test fixtures pair
  from the record for the same reason.

### Fixed

- **The opponent cooldown's pairing half is live.** `pair()` was always handed
  `opponent_cooldown` and `_violates` always read `recent_opponents`, but every
  producer of a roster passed the field through empty: the chain record
  (`State.open_epoch`), the proof context (`chain/block.py`), the node's epoch
  view and the relay config. The constraint could therefore never fire, and the
  enforcement half ran against a relay that had no way to avoid the rematch. Both
  halves are now fed from the same chain state.
- **`tests/conftest.py: build_signed_match` takes the cooldown it certifies.**
  The fixture used to pair with a cooldown of `0` whatever the parameters said,
  which is exactly the mismatch the release fixes; it now pairs with the cooldown
  the proof is verified under, and `chain_match` pairs from the record's hints.

### Notes

- **Upgrading a chain that already has history.** The hint is consensus, so a
  chain that settled proofs before it existed sets `roster_recency_height` to the
  first boundary block under the new rules. Below it a record opens bare and
  verification recomputes today's pairing; from it the window appears and a node
  still running 0.56 refuses the pairing -- the usual reason a rule like this
  names a height instead of applying silently.
- **What changed on the wire.** No model, field, route or hash domain: a block a
  0.57 node builds is one a 0.56 node accepts while `roster_recency_height` is
  `None` and `opponent_cooldown` is `0` (devnet and testnet), and mainnet's
  `NetworkParams` gains one field. `EpochRecord.roster` in a snapshot now carries
  windows instead of empty tuples, which is why the version moves.
- **What it still cannot do.** `funder`, `subnet` and `asn` remain off-chain
  provenance (`node/provenance.py`): consensus cannot derive them, so a relay
  that lets them change a pairing still produces a matchup the chain refuses. The
  hint fixed here is the one the chain can reproduce. `WHITEPAPER.md` and
  `THREAT_MODEL.md` now say that plainly instead of implying the whole soft
  constraint set is enforced.
- Tests: `test_chain_state.py::test_open_epoch_carries_the_cooldown_window`,
  `::test_a_zero_cooldown_records_no_window`,
  `::test_the_cooldown_window_switches_on_at_the_height_its_upgrade_names`,
  `::test_the_cooldown_window_does_not_move_the_roster_root`,
  `::test_a_snapshot_keeps_the_cooldown_window`;
  `test_chain_mempool.py::test_a_proof_settles_against_the_cooldown_window_the_record_carries`;
  `test_verification.py::test_a_cooldown_hint_the_verifier_cannot_see_is_refused`;
  `test_epoch_follower.py::test_a_chain_roster_carries_the_cooldown_window`.

## [0.56.0] - 2026-12-03

The ledger-invariant release. Two findings from
`docs/audits/DEEPSEEK_AUDIT_12_3_26.md` close here: **C-01**, where seven
transaction types debited a fee the sender never had to cover and left a balance
no node could load, and **H-02**, where a take that locked no ETH could hold a
maker's order open forever and a hundred of them could stop a node's order book.
The fee rule is consensus, so read the notes before upgrading a chain that already
has history.

### Added

- **`NetworkParams.balance_invariant_height`** and
  `balance_invariant_active(height)`: the height from which a fee must be covered
  by the sender's balance. `None` -- what every chain launched by this tree gets
  -- means every block, because the rule is the protocol and not a flag.
- **`State.repair_negative_balances()`**: clamps any account's debt to zero and
  returns how many it repaired. A block applies it before its transactions when
  `balance_invariant_height` names that block, so the repair is a consensus event
  every node books at the same height rather than a load-time fixup that would
  leave two nodes with two state roots.
- **`NodeService` verifies a take's Ethereum leg when it can.** With
  `SCCP_ETH_RPC_URL` and `SCCP_ETH_HTLC_CONTRACT` set, `submit_take` reads the
  lock back through `verify_lock_receipt`: the receipt must be deep enough, come
  from the taker's address, and name the maker's beneficiary, hash lock, timelock
  and amount. An unreachable endpoint or an unexpected answer refuses the take --
  fail-closed, because the alternative is a maker locking ZQWX against a hash lock
  nobody funded. A node without an endpoint goes on relaying what it cannot
  disprove: consensus must not depend on a third-party RPC.
- **`OrderBook.retire_swaps(claimed=..., refunded=...)`**, called from
  `_retire_settled_takes` after every block: a take whose hash lock a block
  claimed or refunded leaves the book immediately, so a maker can withdraw or
  re-post as soon as the swap settles instead of waiting out the ETH timelock.
- **`MAX_TAKES_PER_TAKER`** (three): one keypair can no longer spend a node's
  whole take budget, and the refusal names the limit. It sits beside the existing
  one-take-per-order rule, so a take flood now needs several identities rather
  than one.

### Changed

- **A fee is covered, never overdrawn (C-01, consensus).** `validate_transaction`
  now requires the sender's spendable balance to cover `tx.fee` for every type the
  applier debits it for, in one place instead of seven: `unregister`,
  `availability`, `reveal`, `remove_liquidity`, `timeout_dispute`,
  `slash_evidence` and `slash_equivocation` used to debit a fee nobody checked, so
  an account at balance 0 ended at `-fee`. `Account` then refused the state, which
  is what made the bug fatal -- a node that had written that snapshot could not
  load it again. `apply_transaction` repeats the check and raises `StateError`
  rather than debiting, so a caller that skipped validation gets an error instead
  of a debt. An `htlc_claim` or `htlc_refund` keeps its own rule: its fee may come
  out of the escrow it releases.
- **A take expires with its ETH leg, and a block retires it (H-02).**
  `OrderBook._prune` drops a take once `eth_timelock` passes -- by then the SCCP
  leg has expired too, `sccp_margin` blocks earlier -- which frees the order for
  the maker's next cancel and the next taker's attempt. A take is also capped per
  taker, and `withdraw`/`take` see the freed order the moment the record lapses.
- **`OrderBook` guards its own state with a re-entrant lock**, so FastAPI worker
  threads and block ingestion can no longer interleave a read-modify-write on the
  book (audit L-05).
- **A state snapshot is a cache, not an input.** `restore_chain` logs and ignores
  a snapshot that will not load and replays the blocks instead; a *stored tip*
  that disagrees with the block table is still a hard error. Replay was already
  authoritative -- every block is checked against its own header `state_root` --
  so this only removes the case where the cache made the node unstartable.
- **The two order-route docstrings say what the book can actually check** (audit
  I-06): `POST /v1/orders` cannot verify a balance, and
  `POST /v1/orders/{order_id}/takes` cannot verify funding without an endpoint.
  The published OpenAPI description now matches the code.

### Notes

- **Upgrading a chain that already has history.** The fee rule is consensus. A
  chain launched by this tree has it from genesis. A chain carrying a debt from
  the old rule sets `balance_invariant_height` in its `NetworkParams` -- the
  network constant in `sccp/config.py`, not a genesis document the chain carries
  -- to the first block under the new rules, and that block repairs the debt
  before applying its transactions. Below the height both versions validate
  identically; from it, a node still running 0.55 books the block without the
  repair, derives a different `state_root` and rejects it, which is the point of
  a height rather than a silent clamp. Testnet and devnet are recreated with every
  release candidate, so nothing needs migrating there.
- **What changed on the wire.** No model, route, field, hash domain or state root:
  a block a 0.56 node builds is one a 0.55 node accepts, and
  `tests/fixtures/openapi.json` is byte-identical, because the projection drops
  prose and the two rewritten descriptions are prose. The one asymmetry is C-01's
  and it is deliberate: a 0.56 validator also refuses a block whose fee is not
  covered, which 0.55 accepted on the way to a debt the chain could not load. The
  `NetworkParams` field is the one addition, and a genesis that omits it behaves
  exactly as 0.55 did.
- **One behaviour change no version flag gates.** A take now lapses at its ETH
  timelock, which is local bookkeeping and not consensus -- nodes already
  disagreed about their own books.
- `docs/audits/DEEPSEEK_AUDIT_12_3_26.md` gains an appendix mapping every finding
  to the change and the test that pins it.

## [0.55.0] - 2026-12-03

The audit release. Every finding in `docs/audits/CODE_REVIEW_12_3_26.md` is
addressed here, and one of them is a consensus change: mainnet's difficulty never
retargeted, because a ledger kept 11 timestamps and a retarget needs 40. That
makes this a minor bump, and on a chain already past its first retarget height it
is a coordinated upgrade.

### Added

- **`TransactionRecord.body`** on `GET /v1/transactions/{txid}`: the record now
  carries the transaction's decoded payload next to its type and position, so a
  wallet can show a movement without fetching the block or the pool entry. The
  route's docstring promised this; now the field exists (audit I-08).
- **`NodePolicy.read_rate_per_second` and `read_burst`**, echoed by `sccp node
  policy`: the proof-read budget is policy exactly like the write budget, so it is
  published with it instead of only discoverable from a `429`.
- **`sccp.chain.difficulty.recent_timestamp_window(params)`**: the one function
  that decides how many block timestamps a chain retains -- the larger of the
  median-time-past window and the retarget interval.

### Changed

- **Retention is derived from the network parameters (H-01, consensus).**
  `chain/block.py`, `miner/block_builder.py` and `light/headers.py` all truncate
  to `recent_timestamp_window(params)` -- 11 on devnet and testnet, 40 on mainnet
  -- instead of the fixed `MAX_RECENT_TIMESTAMPS = 11`. Mainnet retargets every 40
  blocks, so `next_difficulty` used to be handed 11 of the 40 samples it needs,
  treat the short list as "no retarget" and return the parent's difficulty: a
  mainnet node's `seal_bits` and `k` were frozen at their initial values while a
  light client, which kept `max(MTP_WINDOW, retarget_interval)` itself,
  retargeted at height 40 and refused the node's next header. Two
  implementations of one rule computed two schedules.
- **A retarget handed too few samples now raises `StateError`** instead of
  carrying the parent's difficulty forward. A caller that cannot supply a full
  interval cannot enforce the schedule, and silently substituting a different
  schedule is what froze mainnet.
- **`WriteGuard` is `RequestGuard`**, and a node keeps two: `NodeService.guard`
  for writes and `NodeService.read_guard` (default 50/s, burst 200) in front of
  `GET /v1/state/proof/{key}` and `GET /v1/body/proof/{txid}`. A proof walks the
  trie or hashes a body even though it is a `GET`, so it was the cheap way around
  the write guard (audit M-03). `GET /v1/headers` stays unguarded on purpose: a
  client syncing a long chain must page without spending a budget. The limit
  message now reads "too many requests" rather than "too many writes".
- **`StateProofStep.nbits` is bounded at `PATH_BITS - 1`** in the wire model: a
  step leaves one bit for the branch to turn on, so a document declaring 256 bits
  of prefix is malformed rather than a proof that fails to verify.
  `tests/fixtures/openapi.json` is regenerated.
- **`sccp.chain.state.MAX_RECENT_TIMESTAMPS` is removed.** Use
  `recent_timestamp_window(params)`; the constant was the bug.

### Fixed

- **A forged proof length can no longer crash the verifier (M-02).**
  `state_tree.verify` bounds each step *before* it indexes the 256-bit path, so an
  over-long prefix is a `StateError` and not an `IndexError`; a non-UTF-8 leaf key
  is refused the same way, and `verify_state_proof` treats a stray `IndexError` as
  a rejected proof. The hostile documents are driven through both the wire model
  and the verifier.
- **A non-JSON answer is a transport failure (L-04).** `HttpLightTransport` reads
  `response.json()` inside its `try`, so a `200` carrying an HTML error page is
  reported as the node's failure rather than escaping as a bare `ValueError` and
  being relabelled "malformed header page" by `LightClient._page`, whose catch is
  now `ValidationError` only.
- **`body_proof` hashes one body per request (M-03).** The route tested
  `digest not in items` and then `items.index(digest)`, materialising
  `[coinbase_txid, txids..., proof_ids...]` -- a hash per item -- for every block
  it scanned backwards over. `_body_index` now resolves the position item by item
  and the body is built only for the block that matched; a regression test counts
  the calls. `transaction()` compares ids the same way.
- **`GET /v1/headers` lost a dead branch** and now says what `genesis_hash` is
  for: informational, because a client verifies against the genesis it pins
  (I-07). PROTOCOL.md's light-client section no longer claims the client checks a
  `future_drift` it never had: the client reads no clock (I-05).

### Notes

- **Upgrading a chain that must survive.** A 0.54 node and a 0.55 node agree on
  every block up to the first retarget height -- 40 on mainnet -- because the
  frozen difficulty is what both compute until then. At that height the 0.55 node
  moves `seal_bits`/`k` and the 0.54 node does not, so the two chains split:
  upgrade every node that follows the chain, or start a new one. Testnet and
  devnet are recreated with each release candidate, so nothing needs migrating
  there.
- **What changed on the wire.** Additive: `TransactionRecord.body`,
  `NodePolicy.read_rate_per_second`, `NodePolicy.read_burst`. Tighter:
  `StateProofStep.nbits` is at most 255. No hash domain, block hash or state root
  changes -- a header hashes exactly as it did in 0.54.1, so the retarget is the
  only observable difference in consensus.
- `docs/audits/CODE_REVIEW_12_3_26.md` gains Appendix C, which maps every finding
  to the change and the test that pins it.

## [0.54.1] - 2026-12-02

The release-notes patch. The 0.53.0 bump rewrote this file's `## [0.52.0]`
heading in place instead of adding a section above it, so the finality release --
which had shipped, `pyproject.toml` said `0.52.0` before that commit -- lost its
version line and read as the tail of the incremental-state-root notes: a reader
scrolling down met "The finality release." with no heading above it. The heading
and its date are restored from `1e60460^:CHANGELOG.md`, and the light-client
notes are filed under 0.54.0, the release that carries them.

### Fixed

- **A shipped section's heading, restored from git history.** Renaming the top
  heading is the right move while that section is unreleased -- `7655a34` and
  `599b374` did exactly that, 0.46.0 -> 0.47.0 -> 0.48.0 -- but `1e60460` did it
  after 0.52.0 had shipped, which left the heading gone and the body behind. The
  headings now run 0.54.1, 0.54.0, 0.53.0, 0.52.0, 0.51.1 with no untitled body
  between them.

### Notes

- No code, wire format, consensus rule or hash domain changes. This is a
  documentation patch; a 0.54.0 node and a 0.54.1 node agree on every block.
- `tests/unit/test_version.py` only checks that the *current* release has a
  heading, so a heading dropped from an older section is invisible to the suite:
  the 0.52.0 gap survived a full green run.

## [0.54.0] - 2026-12-02

The light-client release. Until now a wallet either ran a node or believed one.
`sccp.light` keeps headers and proofs and no ledger: it is given one trusted
value -- the genesis hash its network pins -- verifies every header after that
against the header before it, and then checks a state or body merkle proof
against the roots of a header it verified itself. A node that lies about a
balance has to produce a path to a root it never committed to, which it cannot
do. This is a minor release because the package is new and the three routes it
reads are read-only: no wire format, no genesis and no consensus rule changed,
so a 0.53.0 node and a 0.54.0 node accept the same blocks.

### Added

- **`sccp.light`: a client that verifies instead of trusting.** It keeps headers
  and proofs and no ledger. `HeaderChain` verifies each header against the one
  before it from the genesis hash its network pins -- linkage, epoch, median time
  past, the replayed retarget schedule and the seal -- and `LightClient` checks a
  state or body proof against the roots in a header it verified itself. A node
  that lies about a balance has to produce a path to a root it never committed
  to, so `GET /v1/headers`, `GET /v1/state/proof/{key}` and
  `GET /v1/body/proof/{txid}` answer with a proof and a height rather than a
  number to be believed (PROTOCOL.md 14.7). What it cannot do is weigh a branch
  -- the work a block earns comes from its body -- so fork choice stays with full
  nodes.
- **`chain/state.py: state_proof` and `chain/block.py: body_merkle_path`.** A
  state proof returns the committed bytes, the walk and the root it was taken
  from in one call, so a root and a path from different moments cannot be paired;
  the body path marks a promoted lone node with `None`, which
  `verify_body_merkle_path` enforces rather than infers.

### Changed

- **Three routes for light clients.** `node/api/light.py` serves
  `/v1/headers`, `/v1/state/proof/{key}` and `/v1/body/proof/{txid}` under a
  `light` Swagger tag, and `tests/fixtures/openapi.json` is regenerated. Header
  paging is bounded (default 500, max 1,000) and a `from_height` past the tip is
  an empty page rather than a 404, so a client can ask "am I caught up?".

### Notes

- `tests/unit/test_light.py` is deliberately two layers -- `HeaderChain` with no
  node at all, one refusal per `LightFailure`, and `LightClient` end to end
  against an in-process app whose answers a `Rewrite` transport corrupts. The
  second layer proves the client recomputes what it checks by breaking the answer
  rather than by reading a flag.
- The full suite passes 1,748 tests; the web app is unchanged.
- Light clients are unaudited and were never run against a public network. The
  header chain is a signature-free proof-of-work check: it verifies that every
  header is internally consistent and correctly sealed, not that it is the
  heaviest branch.

## [0.53.0] - 2026-12-02

The incremental-state-root release. 0.52.0's `state_root` re-serialised every
ledger leaf on every connected block -- 514.7 ms at 50,000 accounts -- so the
cost of validating a block grew with the size of the ledger. The root is now a
persistent binary radix trie over `sha256(key)`: a block re-serialises one leaf
per changed key and re-hashes one path per leaf, and `State.copy()` shares the
tree instead of rebuilding it.

This is a consensus change: the same ledger produces a different `state_root`,
so **the genesis hash of all three networks moves** and is re-pinned in
`config.py`, `genesis/*.json`, `BOOTSTRAP.md` and `RUN_A_DEVNET.md`.
`HEADER_VERSION` stays `1` deliberately: nothing is live (testnet redeploys on
every merge, mainnet is not deployed), so there is no old fleet to distinguish
from a new one, and a version bump nobody has to act on would only be noise.
Anything holding a pre-0.53.0 data directory has to be rebuilt from genesis --
the state root it recorded cannot be reproduced.

### Added

- **`chain/state_tree.py`.** An immutable radix trie with `set`, `delete`, `get`,
  `prove` and a standalone `verify`. Unary paths are compressed into the branch
  prefix, so 50,000 leaves occupy ~100,000 nodes and a proof is 18 steps.
  Membership *and* absence proofs are supported: an absence proof ends at an
  empty subtree, a different leaf, or a branch whose prefix contradicts the
  query, which is supplied in full so a prover cannot hide a subtree that does
  contain the key.
- **Proof and cold-rebuild tests.** `tests/unit/test_state_tree.py` covers
  membership, absence, order independence, deletion back to a fresh build,
  persistence and forged proofs. `tests/unit/test_chain_state.py` asserts after
  every kind of mutation that the cached root equals one rebuilt from scratch,
  and that a copied state shares the tree without sharing its outcome.

### Changed

- **`State.state_root()` is incremental.** `State._dirty` records the key of
  every leaf that changed (`ensure`, `mark_pool`, `mark_htlc`,
  `mark_swap_commit`, `mark_token`, `mark_finality`), and the root flushes that
  set. The finalised checkpoint is compared rather than tracked, and a leaf count
  mismatch against the registries forces a rebuild, so a leaf written behind the
  dirty set cannot leave a stale root behind. Cost at 50,000 accounts: ~10 ms for
  a 200-account block instead of 514.7 ms to rebuild every leaf.
- **`State.copy()` no longer goes through the snapshot.** It clones accounts
  directly (`Account.clone`) and shares the immutable tree, which is 290 ms ->
  130 ms at 50,000 accounts. `CAPACITY.md` now names the copy as the remaining
  linear term.
- **`PROTOCOL.md` 11** specifies the trie's byte encodings, the compression and
  the proof format; `WHITEPAPER.md` 7.2 summarises it. `scripts/measure_capacity.py`
  measures a block's state cost rather than a root rebuild it no longer performs.

## [0.52.0] - 2026-11-30

The finality release. 0.51.1 treated a decisive game as permanent only as an
economic claim: a heavier branch could still replace the block that settled it.
This release adds bonded checkpoint finality and makes wins-only settlement
explicit. It is a minor release because the block header gains an optional
finality set and the consensus rule that a conflicting branch must not cross a
finalised checkpoint. A 0.51.x node does not accept a block that carries a
finality set, so a fleet upgrades together; blocks with no finality set, and the
genesis hash, are unchanged.

### Added

- **Bonded checkpoint finality (`chain/finality.py`).** At an epoch boundary a
  roster miner may sign a checkpoint, and attestations travel in a later block
  header. The checkpoint is final when signatures cover two thirds of the
  bonded weight eligible at that height. `State.finalized_height` and
  `State.finalized_hash` are committed by `state_root` and survive snapshots;
  `Chain` refuses to adopt a heavier branch whose block at the finalised height
  differs from the checkpoint. The devnet/testnet rule that a zero `min_bond`
  counts each eligible seat once keeps finality testable without capital
  weighting.
- **Finality collection API.** `GET /v1/finality` returns the pending checkpoint
  and collected attestations; `POST /v1/finality/attestations` verifies a
  roster signature and stores it idempotently. `GET /v1/status` reports
  `finalized_height`, `finalized_hash` and `finality_lag`.
- **`slash_equivocation`.** A transaction carrying two signed attestations for
  the same height and different block hashes burns the accused signer's entire
  bonded balance, removes its witness record, de-registers it and bans it.
- **Miner and explorer support.** The engine miner signs a new checkpoint once
  and submits it, the node miner includes collected attestations in the next
  block, and the explorer status bar shows finalised height and lag.

### Changed

- **Settlement is wins-only.** `SettledGame` no longer has a draw branch, and a
  drawn PGN cannot become a proof. Ratings replay remains decisive-only, with
  `draws` retained as an always-zero compatibility field. `GET /v1/games`
  advertises `wins_only: true`, and the list, detail, ratings and PGN surfaces
  label the archive as decisive games.

### Notes

- `tests/unit/test_chain_finality.py` covers the 2/3 threshold, 1/3 rejection,
  non-roster signers, snapshot recovery, conflicting-fork refusal, node
  collection and equivocation slashing. The miner test proves a checkpoint is
  signed once and the next checkpoint advances.
- The full suite passes 1,697 tests; the web app passes 245 tests plus its
  typecheck and production build.
- Finality is unaudited and has not run on mainnet. It requires a live bonded
  quorum; without one the chain keeps cumulative-work fork choice below the
  latest finalised checkpoint.

## [0.51.1] - 2026-11-30

The project goals release. The README now states, in one place, what the chain
is for: an ongoing arena where closed-source and open-source engines compete and
miners are paid to play, a permanent corpus of well-played games, a fully
decentralized and non-custodial network, and a capped, auditable asset to hold
long term.

### Added

- **`README.md` gains a `### Project goals` section.** It sits in "1. The idea"
  between the mechanism explanation and "What this is", and names the four goals
  the rest of the document assumes: the open engine arena, the growing game
  corpus, decentralization and custody, and long-term asset security. The
  wording matches what the tree already implements -- timed relay sessions, PGN
  legality checks, the trustless HTLC bridge, hybrid Ed25519 + ML-DSA-65 keys
  and the 21,000,000 ZQWX cap -- so the goals do not claim more than the code
  does.

### Notes

- No code, wire format, consensus rule or hash domain changes. This is a
  documentation patch; a 0.51.0 node and a 0.51.1 node agree on every block.

## [0.51.0] - 2026-11-30

The settled-games fix for drand networks. 0.50.0 made every epoch boundary on
mainnet and testnet attest a quicknet round and taught `connect_block` to check
that attestation, but the proof checklist was left without the pinned verifier
it needs to re-derive the epoch's beacon. `chain/block.py: _proof_context` built
a `ProofContext` whose `drand_verifier` was `None`, so `verify_beacon` refused
every drand-mixed beacon with "drand signature cannot be verified without a
pinned verifier", and the node rejected every proof at admission:
`POST /v1/proofs` answered `400 proof rejected: ... failed verification: drand
signature cannot be verified without a pinned verifier`. With no proof
admissible, no game could settle: the pool never held one, every block was a
single-transaction heartbeat block, and `/v1/games` stayed empty -- the "this
testnet settles no proofs" state 0.50.1 recorded, here traced to its cause. The
miners were healthy throughout; the relay held finished, co-signed transcripts
the whole time, and re-wrapping one into a proof reproduced the rejection on the
live node.

This is a consensus rule rather than a wire change: a drand network now verifies
the beacon a proof names, exactly as its boundary block already did. That makes
it a minor release -- a 0.50.x node refuses proofs this tree accepts, so a drand
fleet upgrades together -- while no hash domain, header field or state-root
member moves, and devnet is untouched because a beacon without a drand mix never
calls the verifier.

### Fixed

- **A proof's epoch beacon is verified against the pinned quicknet key
  (`chain/block.py: _proof_context`).** The context now carries
  `QUICKNET_VERIFIER`, so `verify_win_proof` can rebuild `B_e` from the reveals
  and the signature the boundary block attested to instead of raising before it
  starts. The round needs no separate `expected_drand_round`: `_check_drand`
  already derived it from the parent's median time past when the boundary was
  accepted and the epoch record is that accepted state, so the verifier can only
  confirm the attestation -- a well-formed signature published for a different
  round still fails the key check.

### Notes

- `tests/unit/test_chain_block.py` pins both directions with real quicknet
  vectors: `test_a_proof_settles_against_a_drand_mixed_beacon` (fails with the
  deployed error before this fix) and
  `test_a_foreign_drand_signature_on_the_beacon_is_refused`. The mixed beacon is
  built by re-deriving the devnet test chain's own epoch record, so the fixtures
  keep their hashes and devnet still runs with drand off.
- Games played on the 0.50.x testnet do not come back: a proof settles only
  inside its epoch's `claim_window`, and those windows closed while the node was
  refusing proofs. Settlement resumes with the first epoch played after the
  redeploy.

## [0.50.1] - 2026-11-30

The deploy fix for 0.50.0. The first `deploy-testnet-miners` run after the drand
release got past `bootstrap` (19 blocks, both boundaries attested) and then
stopped at the seat check: for 1 800 s `/stack/synthetic-fleet.json` never
reported the slow and GNU Chess seats, and the generator's reason was
`the grant to sccpt1q9... never confirmed` for both. Nothing was wrong with
drand. A chain with no proof to settle builds heartbeat blocks, and a heartbeat
block carries exactly one transaction, so the pool drains at one transaction per
30 s block. Every transaction in that queue paid the minimum fee, and
`Mempool.select_transactions` breaks a fee tie by sender address, so the faucet --
whose address sorts after the wallets' and the roster's -- was served only when
nothing else was pending. Its grants sat in the pool while the traffic
container's own wallet fundings and the roster's availability commitments kept
the queue non-empty, and each seat then spent its whole 900 s grant wait on one.

No consensus change: the fix moves the seats off the faucet at run time and out
of that queue.

### Changed

- **The bootstrap funds the two role seats (`deploy/bootstrap_testnet_stack.py`).**
  `--seat-count` (default: every seat the pool defines, 2) sends each one
  `SEAT_FUNDING`, the same 100 coins a runtime grant gave, in block 1 beside the
  four fixed miners and the three clock witnesses. The addresses come from
  `synthetic_miner_creation.extra_miner`, the one place that maps a seat index to
  a key, so the bootstrap funds exactly the account the fleet will register.
  A seat now has only its own registration to land, from its own address and
  nonce, and `docker-compose.yml` spells `--seat-count 2` beside the traffic
  service's `--extra-miners 2`.
- **A seat's registration pays `REGISTRATION_FEE`, 20× the network floor.**
  0.0002 coins of extra fee puts it at the head of a fee-tied queue instead of
  behind every minimum-fee transaction already in the pool. The grant path stays
  as the top-up when a seat drops below `MIN_BALANCE_COINS`.
- **The traffic container logs unbuffered.** `PYTHONUNBUFFERED=1` in
  `docker-compose.yml`: compose attaches a pipe, so Python block-buffered the
  generator's per-cycle and per-retry lines and `docker compose logs traffic`
  showed a single start-up line. The failure above was diagnosed from
  `/stack/synthetic-fleet.json` and the node's access log, not from the process
  that knew why.

### Fixed

- **Seating no longer depends on the faucet's queue depth.** On a chain that is
  settling proofs, blocks carry a whole body and the faucet drains in a block or
  two; on a chain that is not -- this testnet settles no proofs, so every block
  is a heartbeat block with one transaction -- the faucet is the last sender
  served. The seat check's 1 800 s budget cannot be met that way, and the
  previous release's 0.50.0 run plus the two before it only met it because the
  queue happened to be short.

### Notes

- The underlying policy is unchanged and still worth revisiting: with
  `limit=1`, `select_transactions` serves one sender's queue in address order
  until it empties, so a steady stream of minimum-fee transactions from a
  low-sorting address can starve a higher one indefinitely. Changing the
  tie-break or the heartbeat cap is a consensus-policy decision, not a deploy
  fix, and this patch deliberately does neither.
- `tests/unit/test_deploy_bootstrap.py` pins the funded seats (addresses, amount,
  no bond, not on the bootstrap roster) and the bound on `--seat-count`;
  `tests/unit/test_deploy_synthetic_miner_creation.py` pins the registration fee
  above the floor.

## [0.50.0] - 2026-11-30

The drand consensus release. Mixing was a per-beacon flag that nothing supplied:
`epoch_beacon` derived pure commit/reveal beacons, so the roster that controls
the reveal nonces could pick, per epoch, whichever of the two valid beacons
paired it with a colluding account. The network decides now: mainnet and testnet
require a quicknet round on every epoch boundary, and devnet runs with drand off
so fixtures keep their hashes. Consensus changes: the block that opens an epoch
carries `drand_round` and `drand_signature`, `connect_block` rejects a boundary
without them, and round derivation counts from the chain's genesis. A 0.49.0 node
accepts a boundary that carries no attestation and this tree does not, so the two
disagree at the first epoch of a drand network. No `sccp/v2` bump is needed: the
header preimage gains the two keys only when they are present, and a 0.49.0 node
rejects an attested header as an unknown field rather than mis-hashing it.

### Changed

- **`drand_chain` is a network parameter (`PROTOCOL.md` §6).** quicknet for
  mainnet and testnet, `None` for devnet. Only a chain with a bundled verifier is
  accepted, so an unpinned chain fails at configuration time instead of at the
  first boundary, and `beacon_grace_blocks` is gone: the rule is the parameter,
  not a window around it.
- **The epoch-opening block attests a round.** `chain/block.py: connect_block`
  derives the round from the parent's median time past and rejects a missing
  attestation, a round the history does not derive (which would be a free bit),
  a signature the pinned key refuses, an attestation on any other block, and an
  attestation on a beacon-only network. `BlockBuilder` mixes in the
  `DrandAttestation` it is given and refuses to build a boundary block without
  one; it still does no I/O.
- **The node fetches rounds.** `node/drand.py` verifies before caching, retries
  transient failures and never falls back to a drand-less beacon, so an outage
  delays a boundary instead of silently un-attesting it. `GET /v1/drand/{round}`
  serves a round this node verified, for miners with no egress, and
  `node run --drand-url` takes either an endpoint or a `{round}` template pointing
  at a peer's proxy. Without a feed the miner's boundary fails with a message that
  names the flag; `--drand-url ''` is how an operator says boundaries may stall.
- **`drand_round_offset` is replaced by `drand_genesis_time`.** Round 1 exists at
  the chain's genesis second, so the rule is
  `(mtp - genesis_time) // period + 1`. The old field was a constant with no
  chain-specific meaning; a network document that still carries it does not
  load. quicknet's value is `1692803367`, from `GET /{chain-hash}/info`.

### Fixed

- **The drand HTTP path had no version segment.** `DrandFeed` built
  `{host}/public/2/{round}`, which answers 404. The beacon route is
  `{host}/public/{round}`, optionally under a chain hash, and the default endpoint
  now names quicknet's (`api.drand.sh/{chain-hash}`): the un-hashed route does
  answer, with a different chain's signature that the pinned key refuses. The
  first `deploy-testnet-miners` run after the parameter landed stopped here -- the
  bootstrap could not fetch a single round.
- **The round was derived from the Unix epoch.** `mtp // 3 + 1` named round
  598,689,990 while quicknet was publishing round 34,422,262, so every fetch
  answered `425 Too Early` and no node could have sealed an epoch boundary on
  testnet or mainnet. A median time past before the genesis second is now an
  error rather than round 0.

### Notes

- `docs/setup/TESTNET_DEPLOYMENT.md` gained the egress note the change needs: the
  bootstrap and the node both call `api.drand.sh`, and a VM without egress stalls
  at the first boundary.
- `WHITEPAPER.md` §9.4/§17.2, `protocol/drand.py` and
  `docs/design/IMPLEMENTATION_PLAN.md` no longer say the chain does not use drand.

## [0.49.0] - 2026-11-30

The drand release: the optional mix-in described in `PROTOCOL.md` §6 is now
checkable offline. There is no consensus change -- `epoch_beacon` still derives
pure commit/reveal beacons, so every existing chain validates exactly as before
and `drand_used = 0` remains the norm.

### Added

- **Pinned quicknet verifier (`sccp/protocol/drand.py`).** quicknet's chain hash
  and 96-byte G2 public key are constants in the tree, not fetched at run time.
  A beacon's `(drand_round, drand_signature)` is checked with BLS12-381 pairings
  over `SHA256(u64(round))` and the `..._SSWU_RO_NUL_` domain separation tag
  (`py_ecc`, imported only when a signature is actually verified). Malformed
  rounds, wrong-length or off-curve signatures, the wrong round and the wrong
  key all return `False`; only a missing backend raises
  `DrandUnavailableError`, so a broken install is never reported as a forged
  beacon. `tests/unit/test_drand.py` pins four real quicknet rounds.
- **`sccp verify proof` checks drand beacons.** The command injects
  `QUICKNET_VERIFIER` into `context_from_document`, so a `drand_used = 1`
  context is verified offline and a bad signature fails with "drand signature
  does not verify against the pinned chain key". `tests/unit/cli/test_verify.py`
  builds a drand-attested proof end to end and covers accept, bad signature and
  wrong `drand_round`. The library default is unchanged: a caller that builds a
  `ProofContext` itself still supplies `drand_verifier` explicitly.

### Changed

- `py_ecc>=8,<9` is a runtime dependency; `requirements.lock` records its three
  transitive packages. A proof whose beacon has `drand_used = 0` never imports
  it, so the CLI's start-up cost is unchanged.
- `PROTOCOL.md` §6/§9.1, `WHITEPAPER.md` §9.4/§17.2, `THREAT_MODEL.md` §6,
  `README.md` and the operations runbook now state what actually shipped: the
  verifier and the offline check, but not drand-attested production beacons.

## [0.48.0] - 2026-11-30

The privacy release. Two gaps that were recorded deliberately are closed:
commit-reveal swaps (pre-trade privacy beside the clearing auction) and seed
lists that more than one party can publish. Consensus changes: a new
`swap_commit` transaction type, an optional `swap.salt`, and `swap_commits` in
state and in `state_root`. A 0.46.0 node cannot validate a block that carries a
commitment or a reveal; the testnet stack resets on deploy, and a value-bearing
network would need an activation height.

### Added

- **Commit-reveal swaps (`PROTOCOL.md` §10.8).** `swap_commit` publishes
  `H("sccp/v1/swap-commit", {sender, pool_id, asset_in, amount_in, min_amount_out,
  deadline_height, salt})` plus `expires_at_height`; a later `swap` carrying the
  salt is the only reveal, and validation recomputes the digest from that
  payload, so no term can change between the two. `chain/dex.py: swap_commitment`
  is the single definition the wallet, the validator and the applier share.
- **`State.swap_commits`.** `commitment -> {sender, expires_at_height,
  committed_at_height}`, one `swap_commit:<digest>` leaf in `state_root` (so a
  chain that never uses the feature keeps byte-identical roots), pruned at the
  start of the first block past its expiry by
  `State.expire_swap_commits`/`apply_block_body`. A reveal must be mined in a
  *later* block than its commitment and consumes the record, so the pair is
  order-independent and single use.
- **`sccp dex swap --private`.** Commits, waits for the commitment's block
  (`--reveal-timeout`, 120 s; `--node` is required because it polls that node),
  then reveals from a second signed transaction. The
  salt is generated in-process and never printed; `WalletService.build_swap_commit`
  and `build_swap(..., salt=...)` are the two halves for programmatic callers.
- **Multi-publisher seed lists.** `--seed-file` is repeatable and the files are
  unioned; a seed document may carry `publisher` and `updated`, both advisory and
  both shown at startup and in a wrong-network error. `node/discovery.py:
  load_seed_lists`. The bundled `data/seeds.json` now names its publisher, and
  `docs/operations/PEER_DISCOVERY.md` documents running, trusting and publishing
  a list -- including the blunt fact that the bundled one is curated by a single
  party and that independent administrative domains, not entry count, are what
  make a seed set robust.
- `tests/unit/test_swap_commit.py` (18 tests: digest coverage, commit bounds and
  duplicates, reveal matching/expiry/single-use, the two-block block path,
  both-orderings rejection, mempool admission, snapshot and `state_root`
  round-trip, wallet builders) and new seed-document/cli coverage in
  `tests/unit/test_peer_hardening.py` and `tests/unit/cli/test_node.py`.

### Changed

- `PROTOCOL.md` gains §10.8, a `swap_commit` row in §10.2, the seed-document
  fields in §14.4 and a 0.48.0 change-control note in §16. `BIG_PICTURE.md` §6.2,
  `THREAT_MODEL.md` §4/§6/§7, `WHITEPAPER.md` §13.7/§13.2 and
  `IMPLEMENTATION_PLAN.md` no longer record commit-reveal as unbuilt.
- `tests/fixtures/openapi.json` regenerated for the new `TxType` member, and the
  browser's `DOMAINS` registry gains `SWAP_COMMIT` so the web vectors stay in
  step. The browser wallet still signs public swaps; `pending.ts` labels a
  commitment as a private swap commitment.

### Fixed

- **The explorer deploy never loaded its own `nginx.conf`.** `docker compose up
  -d` does not restart a container whose bind-mounted configuration changed and
  the workflow reloaded Caddy but not nginx, so the `Content-Security-Policy`
  block added to `deploy/explorer/nginx.conf` in 33ee680 was uploaded by every
  deploy after it and loaded by none: the origin kept answering with the two
  headers the file had before that commit, and `watch-site.yml` reported `GET
  https://app.proofofchess.com/ sends no Content-Security-Policy` every fifteen
  minutes from 2026-11-30 on a site that was otherwise healthy.
  `deploy-explorer.yml` now reloads the `explorer` service after uploading the
  file (`nginx -t` first, so an invalid file fails the deploy instead of being
  silently ignored) and then reads both origins' headers back with `wget -S`, so
  a stale process fails the deploy rather than the probe. The manual remedy is
  one command, in `docs/setup/EXPLORER_DEPLOYMENT.md`.

## [0.46.0] - 2026-11-29

The Priority 1 hardening release. It closes the DEX execution gap that
`BIG_PICTURE.md` §6.2 recorded (a swap had no expiry and block order moved the
price a later swap paid), pins every engine artefact, gives the node a storage
lifecycle, hardens the peer table and the listener, fills the roster's diversity
fields off chain, and makes a miner survive a relay that restarts. Consensus
changes: the `swap` payload gains `deadline_height` and a block now clears every
swap for a pool at one price. A 0.45.0 node and a 0.46.0 node do **not** agree on
a block containing a swap; there is no in-place upgrade path for a running
network, and the testnet stack resets on deploy.

### Added

- **Per-block DEX clearing.** `chain/dex.py: clear_pool` and
  `chain/tx.py: plan_swaps` price a pool's whole swap batch against the block's
  start-of-block reserves and fill every order at that one price, pro-rata if
  both directions would overdraw a reserve. An order whose share misses
  `min_amount_out` is cancelled (fee and nonce spent, no value moved), so a block
  can never be invalidated by the auction.
- **`swap.deadline_height`.** The last height that may include an order, bounded
  to `[height, height + 1,000]`. `sccp dex swap --deadline-blocks` (default 20),
  the Python wallet (`SWAP_DEADLINE_BLOCKS`), the browser wallet and the synthetic
  traffic generator all set it.
- **Engine artefact pins for networks.** `data/engines.json` gains
  `network_mode`/`networks`; `chess/fetch.py` verifies and installs external
  network files; `chess/engines.py` folds their digests into the certificate
  fingerprint and `sccp miner run --require-pinned-engine` refuses an unpinned or
  mismatched bundle.
- **Storage lifecycle commands.** `sccp chain storage` (database, bodies,
  snapshots), `sccp chain prune --snapshots --keep N`, `sccp chain export-pgn
  --out DIR`, plus a retention rule and restore rehearsal in
  `docs/operations/DATA_LOSS.md`. Block bodies and PGNs are archival and are
  never pruned.
- **Roster provenance.** `node/provenance.py` derives `funder` (first non-faucet
  transfer), `subnet` and `asn` (registered endpoint, opt-in resolution, bundled
  `data/asn_table.json`); `NodeService.epoch` serves them without changing
  `roster_root`.
- **Peer hardening.** `node/p2p.py` gains per-host and per-subnet diversity caps,
  hardened private/unspecified/mapped/zoned address checks, a bounded orphan pool
  (`chain/chain.py: MAX_ORPHANS`) and paged pull-sync over
  `GET /v1/blocks/bodies` with a per-sync request budget. `sccp node run` gains
  `--peer-file`, a low-peer warning, `--tls-cert`/`--tls-key`,
  `--i-terminate-tls-elsewhere` and `--resolve-endpoints`.
- **Opt-in discovery.** `node/discovery.py` reads a seed list (bundled
  `data/seeds.json`), vets every resolved address and pins each connection to a
  vetted IP with `Host` and TLS SNI preserved; `--discover`, `--seed`,
  `--seed-file`, `--discover-seconds`.
- **Miner relay failover.** `RelayPool` (`miner/engine_miner.py`) tries configured
  fallbacks only on transport/5xx failures (`--relay-fallback`), and a miner now
  re-bases a match after a relay restart instead of refusing it.
- **`docs/design/ECONOMICS.md`**: issuance, bond and reward arithmetic, the
  self-play return, and what each attack costs.

### Changed

- `POST`-free API addition: `GET /v1/blocks/bodies` (whole blocks, paged) for
  pull-sync; `tests/fixtures/openapi.json` regenerated and `PROTOCOL.md` §14.1
  updated.
- `PROTOCOL.md` §10.7, §14.3-14.6; `BIG_PICTURE.md` §6.1-6.2, §7.6, §10;
  `THREAT_MODEL.md` §4; `WHITEPAPER.md` §13.7, §15.4-15.5;
  `IMPLEMENTATION_PLAN.md` §2.3; `docs/operations/TLS_AND_DNS.md` and
  `docs/operations/DATA_LOSS.md`.
- **Documentation is back in sync with the 0.45.0 tree.** The audits index now
  lists the 2026-11-29 delta review; the generated API description stops claiming
  every response body carries a network id (the raw transcript carries it in its
  certificate) and includes `/v1/faucet` in the shared write bucket; the node and
  relay API tables use the declared parameter names; and the web-origin and
  supported wallet-tab descriptions, vitest/Foundry test counts,
  timeout-claim submission and write-rate limits, and release-train pointers
  match the code.

### Fixed

- **The landing page's applications grid no longer ends in a blank column.**
  Retiring the Play card left its route off the page but left its space on it:
  the grid is six columns wide, Explorer and Wallet spanned three each, and DEX
  and Bridge spanned two each, so the last row finished four columns in and the
  section ended in an empty third. The four cards are now an even two-by-two
  grid — one per row below 780px — so the block is balanced at every width
  without advertising a route the app does not serve.

## [0.45.0] - 2026-11-29

The remediation release for the second audit of 2026-11-29
([`docs/audits/DEEPSEEK_AUDIT_11_29_26.md`](docs/audits/DEEPSEEK_AUDIT_11_29_26.md),
Appendix B). Two findings let anyone with HTTP access to a node take it out of
the network without touching a consensus rule: a refused gossip envelope could
suppress the genuine object, and `/v1/gossip` was the one write route outside
the rate guard and outside any concurrency bound. Two more weakened the wallet
and the deployed site: a keyfile could name a scrypt cost of seven CPU-days for
one unlock, and the wallet origin served the bundle with no
`Content-Security-Policy` and no anti-framing header. No block, transaction or
envelope changes shape -- everything here is local validation, a limit or a
header -- so a 0.44.0 node and a 0.45.0 node agree on every rule and share a
chain.

### Fixed

- **A rejected gossip envelope can no longer suppress the genuine object.**
  The dedupe cache recorded an object's id *before* applying it, and
  `/v1/gossip` only checks an envelope's signature when the sender's key is
  already known (a stranger may relay a block, proof or transaction because the
  ledger re-validates it). So one unauthenticated envelope carrying a forged
  object was enough to have the honest copy dropped as a duplicate when it
  arrived -- a suppression primitive reachable from any client, not a
  corruption one, since nothing forged was ever stored. `handle_gossip` now
  calls the new `GossipCache.forget` when `apply_gossip` raises, so the cache
  records what this node applied rather than what it was asked to consider, and
  the id stays claimable by the genuine article.

- **A gossip id is now derivable only from a valid object.** The other half of
  the same finding was that `txid` and `cancel_id` cover a transaction's body
  but not its signature, and `proof_id` is a digest of public fields, so any
  forged copy recomputed the id of the object it imitated. Gossiped
  transactions now hash `txid + signature` and gossiped proofs hash the whole
  signed proof (`object_id_of`), which means only the signing key can mint the
  id of an object -- the same property a block hash already had. Gossip ids are
  receiver-local (the envelope carries no id field), but a deployment that logs
  or relays on `object_id == txid` should expect the new form.

- **`/v1/gossip` is inside the write guard.** The route applied blocks, proofs
  and transactions -- the most expensive work a node does on request -- and ran
  unbounded on the threadpool with no token-bucket entry, so a burst of replays
  queued behind every read and every other write. It is now `async`, takes the
  same `client_identity` bucket as the other writes, and runs behind
  `GOSSIP_CONCURRENCY` (2), a limiter *separate* from `PROOF_CONCURRENCY` so a
  flood of cheap envelopes cannot hold the queue proof submissions need (or
  vice versa). `/v1/policy` and `PROTOCOL.md` section 14.1 list the route with
  the others.

- **A keyfile can no longer name an unaffordable scrypt cost.** The cost of one
  derivation is chosen by whoever wrote the file, and `cryptography` 50 has no
  `maxmem` knob, so "open this keyfile" was a request to burn as much CPU as
  the header named -- a measured `n=2**19, p=524287` is about seven CPU-days for
  one wrong passphrase. `KdfParams.check_bounded` now refuses `n` outside
  `2**10`..`2**20`, `r > 16`, `p > 4` and `n*r > 2**23` (1 GiB of memory, the
  ceiling a browser's `@noble/hashes` applies by default) in
  `KeyfileHeader.__post_init__`, so the reader and the writer both enforce it
  and this wallet cannot produce a file it would itself refuse. `keystore.ts`
  mirrors the bounds in `parseKeyfile` and `createKeyfile`. `derive_key` is
  deliberately left unbounded -- a harness has to be able to measure what a
  hostile header would have cost -- and its docstring now says so.

### Security

- **The wallet and the landing page send `Content-Security-Policy`,
  `X-Frame-Options: DENY` and `Referrer-Policy: no-referrer`.** The page was
  served without any of them: no `frame-ancestors`, so a passphrase could be
  collected through a framed copy of the real app, and no `script-src`, so an
  injected script had the whole origin. The policy is `script-src 'self'`
  (the bundle has one external module entry and no inline script),
  `connect-src 'self'`, `object-src 'none'`, `base-uri 'none'`,
  `frame-ancestors 'none'`, plus `'unsafe-inline'` for styles only, because
  `index.html` carries a small inline `<style>`. The apex landing page has no
  script at all and gets a stricter policy. nginx drops inherited `add_header`
  as soon as a location sets one, so the block is repeated in all six locations
  and `tests/unit/test_deploy_explorer_headers.py` walks the config to keep it
  that way; `watch-site.yml` now fails if the deployed origin stops sending it.

- **The CLI says when a secret came from a weaker place.** `--nonce-secret` is
  visible in `ps` and in shell history, and `SCCP_WALLET_PASSPHRASE` is
  inherited by every child process and readable from `/proc/<pid>/environ`;
  both still work -- a fresh devnet secret on a laptop is not a secret -- but
  each now prints a one-line warning on stderr naming
  `--nonce-secret-file`/`--passphrase-file` (mode 0600), which are documented
  first in `--help` and are quiet. `PASSPHRASE_ENV` is described as the legacy
  fallback it is.

### Changed

- `PROTOCOL.md` section 14 documents the object-id derivation, the
  record-only-what-was-applied rule and the two limiters; `THREAT_MODEL.md`
  gains a suppression row and an updated write-flood row; `OPEN_A_WALLET.md`
  documents the KDF bounds and `EXPLORER_DEPLOYMENT.md` the response headers.
- `/v1/gossip`'s docstring now says the signature is checked when the sender's
  key is known, which is what the code does.

## [0.44.0] - 2026-11-29

A maintainability release. Nothing here changes behaviour, a consensus rule, a
wire format or the CLI surface: `sccp --help` renders byte for byte what 0.43.0
rendered, the generated OpenAPI document is unchanged, and the test count only
moves for a parametrisation. What changes is where the code lives. The three
places where unrelated domains shared one file -- `cli.py`, `create_app` and
`test_cli.py` -- are now packages that mirror the domains they serve, and a
complexity budget keeps them from re-merging.

### Added

- **A cyclomatic-complexity budget.** `ruff`'s `C901` is now selected with
  `max-complexity = 20`, so `make lint` rejects a new function above that
  instead of leaving it to be noticed in review. The thirteen functions already
  over the line carry `# noqa: C901  complexity N` with the score at the call
  site, so the debt is visible where it is paid; the worst is
  `protocol/verification.py:verify_win_proof` at 57. The follow-up is to lower
  the threshold and delete the matching `noqa` as each function comes apart.

### Changed

- **`src/sccp/cli.py` is now a package.** The 5,002-line module became
  `src/sccp/cli/`, one module per sub-app (`wallet`, `node`, `token`, `miner`,
  `chain`, `dex`, `bridge`, `verify`, `matchmaker`, `witness`, `devnet`,
  `faucet`) plus `_support` for the shared option validation and output
  helpers, `_node_client` for the node HTTP client, `_apps` for the `Typer`
  objects and the wiring order, and `__init__` for the root callback. The
  largest module is now 968 lines rather than 5,002, and a command's module
  answers "what does this sub-app do" without scrolling past twelve others.
  `src/sccp/cli:app` is still the entry point and `python -m sccp.cli` still
  works, so scripts and the console script are unaffected.

- **`create_app` is five routers.** `node/app.py` fell from 784 lines to 324:
  the route declarations moved to `node/api/{node,chain,ledger,chess,defi}.py`,
  each exposing `register(app, service)` over the domain it names. `app.py`
  keeps the middleware, the exception handlers and the assembly order. The
  modules register on the app directly rather than through
  `APIRouter`/`include_router`, because FastAPI 0.162 keeps inclusion lazy: an
  included router is a marker in `app.routes`, not a flattened route, and the
  pinned test that walks `app.routes` would no longer see the endpoints.

- **`tests/unit/test_cli.py` is now `tests/unit/cli/`.** The 4,186-line module
  became a `conftest.py`, a `_helpers.py` and one `test_<sub-app>.py` per CLI
  module, so a failing command test names its own domain. The split moved every
  `monkeypatch.setattr(cli, ...)` onto the module that now reads the name --
  a test that patched the old namespace would otherwise pass while patching
  nothing -- and `recorded_node` now patches `NodeClient` at both construction
  sites, since `_support` and `_node_client` each import it.

- **The three monster commands are sequences of named steps.** `node run` went
  from 159 body lines to 52, `miner run` from 131 to 79 and
  `dex register-token` from 94 to 44, which also drops them under the new
  complexity budget. The steps carry the resolved options in small dataclasses
  (`_NodeRunLimits`, `_MinerTally`, `_TokenRegistration`), so the transaction a
  command signs and the `--json` document it prints are built from one value
  instead of two traversals of the same arguments.

## [0.43.0] - 2026-11-28

This release gives the node's HTTP API a CLI counterpart: the views the explorer
renders are available as terminal commands, each can hand off to the matching
browser route, and the machine-local pending journal and token notes can be
inspected and trimmed without editing JSON. It changes no consensus rule or wire
format.

### Added

- **The node and explorer are readable from the CLI.** `sccp node status`,
  `mempool`, `difficulty`, `epoch`, `peers`, `account`, `block`, `tx`, `match`,
  `ratings`, `miner-rating`, `tokens` and `token` print the same documents the
  explorer renders; `--web` prints the matching explorer URL and `--open` opens
  it in the browser. The token views print the full record, holders, token
  transactions and miners, while `sccp node token note approve|show|forget`
  keeps this machine's description and approval under `--data-dir` without
  hiding a node's own rejection. `sccp wallet pending list|forget` reads and
  trims the local submission journal -- one transaction or `--all` on the
  selected network -- so a rejected or replaced transaction can be dropped
  without editing JSON by hand. The pending journal and token notes are local
  state; neither is gossiped.

### Changed

- **The six-miner testnet is documented as it runs.** `README.md`,
  `deploy/README.md`, the setup pages and the operations runbooks now distinguish
  the four fixed Stockfish seats from the two traffic-owned role seats, describe
  the relay's own witness plus the two independent `sccp witness run` services,
  and state the testnet clock and bond values that ship (`coinbase_maturity` 40,
  `claim_window` 128, `clock_witness_quorum` 1, witness bond 1 coin). The init and
  bootstrap docstrings and the relay-config instructions now match the code: a
  fresh bootstrap writes `relay.json`, while a run against an already
  bootstrapped chain keeps the existing file. The setup and operations pages also
  state the finite match window: fixed miners and witnesses are registered for
  `registration_epochs` (20 testnet epochs) and nothing renews them, so a long-run
  stack needs the `down -v` reset. The incident pages also distinguish a
  proof-bearing block from a proofless heartbeat block: a rising RPC `height` is
  not evidence that matches run, so triage reads `witnesses` and each block's
  `proofs` instead.

## [0.42.0] - 2026-11-28

The 2026-11-28 audit (`docs/audits/DEEPSEEK_AUDIT_11_28_26.md`) is remediated
here: F-01 to F-09 and F-11 to F-13 each have a fix, and most are pinned by a test;
F-10's one actionable note -- a lock with no timelock cap -- is capped in the
contract as well as in the order book. F-10's other notes are informational and
stay as written. None of this changes consensus: the hash domains, the transaction
formats and the block rules are untouched, and the one new domain,
`sccp/v1/order-cancel`, covers an off-consensus message.

### Added

- **A maker can withdraw an own order; nobody else can.** `POST
  /v1/orders/{order_id}/cancels` takes a `Cancel` hybrid-signed over
  `H("sccp/v1/order-cancel", {network, order_id, maker_sccp})`, so withdrawing
  needs the order's own key and no operator credential. The route refuses a cancel
  signed by anyone but the maker, one that names a different order than its URL,
  and one for an order that already has a taker -- that taker's ETH is locked
  against the order, so the swap must run to its claim or its timelock. A cancel
  this node cannot apply is a success with `removed: false`, so a retry and a
  relayed copy are idempotent. Cancels gossip as a new `cancel` kind; its object
  id hashes the body digest *with* the signature, because an id derived from the
  public body alone could be burnt by any relayer holding a garbage signature, and
  the maker's real cancel would then be dropped as a duplicate.
  `sccp bridge cancel --order-id` signs and posts one, and so does the explorer's
  `#/bridge → Sell ZQWX → My orders → Withdraw order`, which signs with the
  unlocked wallet's own key: withdrawing needs a terminal in neither client.
- **Ethereum transactions can be signed locally.** `bridge/evm.py` adds
  Keccak-256, secp256k1 ECDSA with deterministic nonces, RLP and the EIP-155
  signing payload, so `sccp bridge eth-lock`, `eth-claim` and `eth-refund` accept
  `--eth-key-file` (a file holding one 32-byte key, refused unless it is `0600`)
  and submit the signed bytes with `eth_sendRawTransaction`. `--from` stays for an
  unlocked node account, which is how Anvil works; beside a key file it is
  optional and must match. No new dependency: the primitives are pinned to the
  EIP-155 worked example, the contract's selectors and its `Locked` topic rather
  than to themselves.
- **Expensive writes are rate-limited per client, and bodies are capped.** A token
  bucket (20 writes/s, burst 100) now guards `/v1/tx`, `/v1/proofs`, `/v1/blocks`,
  `/v1/faucet`, `/v1/orders`, takes and cancels, and a pure-ASGI middleware
  refuses an oversized body before a route parses it: 32 KiB for a transaction or
  an order action, 4 KiB for a faucet request, 384 KiB for a proof, 2 MiB for a
  block or a gossip batch. A node behind a proxy opts in with `sccp node run
  --trust-proxy`, and only the rightmost `X-Forwarded-For` entry is read, and only
  from `SCCP_FORWARDED_ALLOW_IPS`. `GET /v1/policy` publishes every limit, so a
  wallet can read them instead of discovering them through a rejection.
- **The mempool is bounded, priced and evicts by queue.** Pending transactions are
  capped by bytes and per sender, pending proofs by bytes, and a transaction below
  the node's own fee per canonical byte is refused even when it clears the
  consensus minimum. Under pressure the pool ranks the other senders' queues once
  and drops the cheapest *whole* queue: a sender's transactions are only valid in
  nonce order, so evicting one of them would orphan the rest, and a flood of cheap
  transactions now costs its sender its own queue and nothing more.
- **A node's admission policy is readable from both clients.** `sccp node policy`
  prints `GET /v1/policy` (the mempool and proof caps, the fee floor, the body cap
  and the per-client write rate), and the explorer's dashboard shows the same
  numbers, so a wallet can size a proof or a transaction instead of learning the
  bound from a `413` or a `429`.
- **The HTLC contract has a test suite.** `contracts/test/EthHtlc.t.sol` runs
  against a pinned forge-std submodule and covers lock, claim, refund and the
  timelock cap.


### Changed

- **Both clients check a bridge timelock the way the node does.** `sccp bridge
  take` refuses an `--eth-timelock` that is not in the future or is more than
  `MAX_ETH_TIMELOCK` (seven days) away before it asks the node anything, as
  `sccp bridge eth-lock` already did, and its help now names the cap. The
  explorer's `lockEth` calls a new `checkEthTimelock`, pinned against the same
  boundaries, so a browser cannot sign a lock the contract would revert.
  `--max-proof-bytes` joins `--mempool-bytes` on `sccp node run`, and the mempool
  flag's help now says `0` means unbounded, which is what the pool does.
- **A gossiped peer URL is a hint, never an instruction.** A `peer` envelope is
  applied only from a sender whose key this node can verify; the URL must be
  `http`/`https` with no credentials, query, fragment or private, loopback or
  link-local literal, unless an operator named the peer; untrusted entries age out
  first and are evicted before trusted ones; and a URL learned from gossip is
  never a fanout target. The dedupe cache keeps one 4096-id bound per gossip kind
  instead of one shared set, so a transaction flood cannot make a block or proof
  id look new again.
- **The deploy stack enforces the same limits at nginx.** The explorer's
  `nginx.conf` gains `limit_req`/`limit_conn` on the node's write routes,
  `client_max_body_size 2m`, and a loopback `real_ip` setup so the node sees the
  visitor's address; the Compose node sets `SCCP_TRUST_PROXY` with loopback
  `SCCP_FORWARDED_ALLOW_IPS`, so a direct caller on :8645 still cannot choose its
  own bucket. `docs/setup/EXPLORER_DEPLOYMENT.md` documents the pairing.

### Fixed

- **The site probe could not open or close its issue.** `watch-site.yml` never
  checks the repository out, and `gh` reads the repository from the git remote,
  so every `gh issue list` died with `failed to run git: fatal: not a git
  repository` before it reached the API. A healthy tick therefore went red on
  "Close the outage issue" instead of closing anything, and a real outage would
  have failed to open the issue the probe pages with. The job now names
  `GH_REPO: ${{ github.repository }}`, which is the documented way to point `gh`
  at a repository it cannot infer from the working directory, and a test holds
  the workflow to it.

- **The browser port knew one hash domain fewer than the node.** `canonical.ts`
  was missing `sccp/v1/asset`, so a browser that had to hash an asset id refused a
  domain the node accepts. A test now compares the TypeScript registry with
  `sccp.serialization.Domain` in both directions.

### Security

- **Neither leg of a swap can be locked for years.** `EthHtlc.lock` rejects a
  timelock more than `MAX_TIMELOCK` (7 days) away, and `verify_take` applies the
  same week to the ETH leg of a take, so a taker can no longer name a ten-year
  lock to strand a maker or kill an order through `take_for`.
- **Transcripts and the relay store are private to the service account.** Both
  writers create their temporary file `0600` inside a `0700` directory and rename
  it into place (`protocol/transcript.py`, `miner/matchmaker.py`), so another
  local user cannot rewrite a signed game between the read that validated it and
  the replay that pays for it.
- **A receipt is checked against what the endpoint itself reports.**
  `bridge/eth.py` refuses a receipt whose transaction hash, `to`, `from` or status
  disagrees with the request and a block ahead of the endpoint's own tip, and
  counts confirmations from that tip -- an endpoint that invents a receipt must
  not produce a bridge proof of payment.
- **The audit itself is checked in.** `docs/audits/DEEPSEEK_AUDIT_11_28_26.md`
  records the review, and `docs/design/THREAT_MODEL.md` gained rows for the
  timelock cap, order withdrawal, peer-URL handling and mempool pressure, each
  naming the test that pins it.

## [0.41.0] - 2026-11-28

### Added

- **The host recovers its own network.** `deploy/host/` installs
  `sccp-network-watchdog.timer`, which probes the GCE metadata server once a
  minute and, when it stops answering, escalates `networkctl reconfigure` → link
  down/up → `systemd-networkd` restart, logging each rung to the journal. It is
  installed by `deploy-testnet-miners.yml`, so a rebuilt VM gets it back.
- **A scheduled probe of the public site.** `watch-site.yml` runs every fifteen
  minutes, checks the API, the relay and the landing page, and asserts `height`
  advanced over a minute. A failure opens one "Site down" issue and fails the
  run; a passing tick closes the issue.
- **A wedged container is restarted, not left running.** `docker-compose.yml` runs
  a pinned `autoheal` sidecar that restarts the `node`, the `relay` or any of the
  four `miner`s once its healthcheck has failed. `restart: unless-stopped` only
  reacts to a process exiting, and the 2026-11-28 failure was a node that never
  exited and never served. The node's healthcheck start period grows to 300s so a
  `chain.sqlite` replay is never mistaken for a wedge and restarted mid-replay.
  The miners have no port to probe, so `sccp miner run --heartbeat-file` touches a
  file after every relay poll and the healthcheck measures its mtime: a seat whose
  engine hangs stops beating and is restarted, where before it stalled the chain
  with its container reporting `running`. Five silent minutes, because the loop
  ticks whether or not the seat has a game.

### Fixed

- **The 2026-11-24 outage: four days down with the instance RUNNING.** On
  November 24 systemd-networkd logged `ens4: Could not set DHCPv4 address:
  Connection timed out` and then `ens4: Failed`, which is terminal: it stopped
  retrying and nothing on the host re-ran DHCP. The stale address survived until
  a later live migration took it, after which SSH, 80, 443 and 8645 all timed out
  while systemd, Docker and every container stayed healthy. A reset restored
  service; the watchdog above is what keeps the next migration to a blip. The
  serial-console signature and the repair ladder are in
  `docs/operations/PRIMARY_DOWN.md`.

## [0.40.0] - 2026-11-22

### Added

- **The explorer has a token page.** `#/tokens/<reference>` shows a token's
  name, ticker, ticket, token id, variant, genesis/premine mint, current supply,
  top holders, token-touching transactions, the miners that settled its proofs,
  and an explorer-maintained description that is explicitly outside chain state.
  Unapproved tokens get the same chain-derived page with a generic warning that
  the explorer has not preapproved them; their creator-supplied name and ticker
  are not endorsed. The overview token list, game pages and miner pages link to
  it. The page reads one new chain-derived route,
  `GET /v1/tokens/{reference}/overview`.

### Changed

- **The inactive-wallet strip no longer mentions the hidden Play page.** It now
  reads `unlock the wallet to use DEX or Bridge`.

### Removed

- **The read-only mirror and its automation were removed.** The `deploy-edge`
  workflow, the `deploy/edge/` Compose stack, the mirror runbook and the
  remaining mirror references are gone. The testnet now runs only the primary
  node; the stack and explorer deploy workflows are unchanged.

## [0.39.0] - 2026-11-22

### Fixed

- **A winning miner can build a proof for a chain-registered token.** The normal
  win path now passes the miner's registered variant definitions into
  `proof_from_transcript`, so PGN validation resolves variants such as
  `token-0960` (Chess960) instead of failing with
  `PgnValidationError: unknown variant`. The timeout path already did this.

## [0.38.0] - 2026-11-22

### Added

- **A custom token can pin its own start position.** `register_token` accepts an
  optional `start_fen`; the position is canonicalised, validated under the
  token's ruleset, and stored immutably. Every match starts from it, token
  opening lines replay from it, and certificates/PGNs carry the canonical `FEN`
  with `SetUp "1"`. A FEN-only token defaults to `opening_book = "none"`.
  A pinned start overrides a beacon-selected ruleset start such as Chess960.
  `sccp dex register-token` exposes the field as `--start-fen`, and the node's
  token view reports it. This is a consensus-validity change: old nodes reject
  registrations with the new payload field until upgraded.
- **A custom token has a user-chosen name and ticker, and names may repeat.** A
  `register_token` claims a unique `ticket`, but the ticket is a registration
  serial, not a ticker: it derives the internal variant `token-<ticket>` and
  salts the token id while `display_name` and `symbol` are display metadata. A
  ticket is 16 lowercase hex characters (a 2^64 namespace); four-digit short
  tickets remain valid for C960 and pre-existing registrations. `sccp dex
  register-token` takes `--name` and `--ticker` alongside `--ticket` and
  generates a 16-hex ticket when `--ticket` is omitted. Two tokens may share both
  a name and a ticker and remain distinct because their ids differ; a lookup by
  a shared name or ticker is reported as ambiguous.
- **Token clocks support increment, delay and sudden death.** A custom token can
  now declare `time_control_delay_ms` alongside the initial time and increment.
  Delay is free time at the start of every turn (`300+5d` in a PGN), increment
  adds time after every move (`300+5`), and `300+0` is sudden death; a control
  uses one bonus mode or the other, never both. `sccp dex register-token`
  accepts a single `--time-control 300+5d` tag as well as the three millisecond
  flags, and the node API, certificate payload, clock receipts, timeout
  arithmetic, relay, miners and explorer all carry the chosen control.
- **FIDE-style multi-period clocks count opening plies without charging them.**
  A token can declare `time_control_first_moves` and later `time_control_periods`
  (for example `40/5400+0:20/1800+30`). Each period's initial time is added to
  both clocks at its ply boundary, not used to reset them. The certified opening
  advances the board and can unlock a period, but neither seat pays for those
  moves; the relay starts the first timed turn with the opening's accumulated
  period time already credited. Clock evidence remains a suffix: its first
  signed receipt anchors both absolute clocks, while every later receipt is
  checked against the period in force at its total board ply.
- **A registered token can carry its own opening book, with a verifiable
  fallback.** Lines declared at registration are canonicalised to SAN and
  selected like a packaged book. A line that does not replay legally from the
  token ruleset's start is replaced by the ruleset's fixed initial position with
  `book_version = "none"`, `line_id = 0` and no moves, so relay, miner and
  transcript verification agree on the same deterministic opening.

### Changed

- **C960 is now an ordinary custom token, not a built-in asset.** `NetworkParams`
  no longer ships a `chess960` variant: only native standard chess is built in.
  Every genesis document registers C960 as a normal `TokenRecord` with ticket
  `0960`, display name `Chess960`, ticker `C960` and the `chess960` ruleset, so
  its internal variant is `token-0960` and its asset id is derived from the same
  `{kind, ticket, decimals, ruleset}` hash as every other registration. Balances,
  pools, transfers, miners, relays, witnesses and the explorer therefore use the
  custom-token path for C960; the genesis records are re-pinned and the CLI/deploy
  commands use `--variant token-0960` and the 64-hex C960 asset id on DEX
  commands.
- **The mainnet 2-bps premine moved to a fresh key before launch.** The single
  `sccp-bootstrap` tranche in `genesis/mainnet-premine.json` now pays to
  `sccp1qxl7upkxas5hhz5enrt5ydmzlymzzw58umrncd5pgtt9795pshtvqchkd0n`, and
  `MAINNET.genesis_hash` is
  `e7949a3123a042ffcd683bfa6cd8beab0507b51f99b882a4dc7fe0646bf5d628` after the
  C960 token record was added at height 0. The keyfile and its passphrase are
  local only under `.secrets/`, which is git-ignored; no private key material is
  committed.

## [0.37.0] - 2026-11-21

### Changed

- **Mainnet's bootstrap grant is 2 basis points instead of 1.** The single
  `sccp-bootstrap` tranche in `genesis/mainnet-premine.json` now allocates
  4,200 ZQWX (2 bps of the 21,000,000 ZQWX cap), and
  `scripts/make_genesis.py` pins the manifest total to exactly two basis points.
  The initial standard-chess k=3 roster - four miners at 500 ZQWX plus three
  clock witnesses at 50 ZQWX - needs 2,150 ZQWX, leaving 2,050 for fees,
  slashed-bond top-ups and additional miners. It is a bootstrap budget, not
  enough to fund full target throughput at k=3; the roster is expected to grow
  from mined subsidies and fees.
- **Mainnet launches standard-chess mining first.** C960 remains mined-only and
  has no genesis allocation. A later C960 launch is not a way to avoid holding
  ZQWX: C960 operators still need native coins for transaction fees and the
  10-ZQWX timeout bond.
- **The mainnet genesis hash is re-pinned.** `genesis/mainnet.json` now carries
  4,200 ZQWX and `MAINNET.genesis_hash` is
  `81220e4bdc81b01651cd1b87bd6aa1c83bea6d9caaf16e1d88658110423a670a`. The
  README, `PROTOCOL.md`, `BIG_PICTURE.md` and `WHITEPAPER.md` document the
  allocation and the standard-first launch plan.

## [0.36.6] - 2026-11-21

### Added

- **Addresses are searchable in the explorer.** The Blocks search box now
  accepts a bech32 account address as well as a height, block hash or
  transaction id, and opens `#/accounts/<address>`. The address is decoded
  locally first — checksum, program length and the node's current `address_hrp`
  — so a typo or an address for another network is a search miss rather than a
  request the node answers with a 400.

## [0.36.5] - 2026-11-21

### Changed

- **Testnet is back to one win per block.** The two-proof floor deployed in
  0.36.4 made proof settlement unreachable for the four-miner testnet roster:
  each variant has only one possible opponent, while a block's proofs must name
  distinct opponents. Every post-bootstrap block therefore fell back to a
  heartbeat and no game could settle. Testnet now starts at
  `wins_required = 1` and sets `k_min = 1`, restoring the pre-0.36.3 difficulty
  and the matching genesis hash. The deploy check no longer enforces a two-win
  floor. A testnet chain built with `wins_required = 2` has to be rebuilt.

## [0.36.4] - 2026-11-21

### Fixed

- **Testnet keeps two proofs per block after retargeting.** The first difficulty
  window includes the pinned 2023 genesis timestamp, so the 0.36.3 chain read
  the 2026 bootstrap as years slow and lowered `wins_required` from 2 to 1 at
  height 10. Testnet now sets `k_min = 2`: retargeting can still raise the win
  count and adjust the seal, but it cannot undo the two-proof requirement. An
  existing testnet chain has to be rebuilt, because its height-10 header
  declares the old value. The deploy smoke check now also fails when
  `/v1/difficulty` reports fewer than two wins, so this cannot ship silently
  again.

## [0.36.3] - 2026-11-21

### Changed

- **Testnet now requires two wins per block.** Raising the testnet
  `wins_required` from 1 to 2 makes ordinary testnet blocks carry two PGNs, so
  the block explorer's multi-game rendering is exercised without a synthetic
  chain. Devnet keeps `wins_required = 1`, and the testnet genesis hash is
  regenerated because the genesis header commits to the initial difficulty.

### Fixed

- **The Play page no longer strands a committed seat before its reveal.** After
  a successful availability transaction the page checked the *current* epoch's
  revealed-availability set, which cannot contain a commitment for an epoch two
  ahead. It therefore offered `Commit availability` again instead of advancing
  to `wait-for-reveal`, and never enabled `Reveal nonce`; the reveal window
  closed and the seat never reached a roster. The stage is now driven by the
  nonce this tab committed, reveals in epoch `E-1`, and only asks for a fresh
  commitment once that window has passed.

## [0.36.2] - 2026-11-21

### Added

- **Wallet History shows pending transactions immediately.** Every action that
  signs a ledger transaction — a wallet transfer, a faucet grant, a DEX swap or
  liquidity change, a bridge HTLC and the miner register/availability/reveal
  flow — writes a local pending row before the node is asked. The row says
  `sending`, then `pending`, and is retired by the node's transaction-status
  endpoint or the committed nonce, at which point History scans the new block.

## [0.36.1] - 2026-11-21

### Added

- **Landing-page links unfurl with a branded card.** `proofofchess.com` now
  advertises a 1200×630 `og-image.png` through Open Graph and Twitter image
  metadata, so chat clients and social sites show the chess-board preview
  instead of a bare link. The image uses the same headline, palette and board
  illustration as the page.
- **`/v1/games` reports whole-chain totals.** `GameList` now carries `total`
  (settled proofs plus proofs still in the pool) and `pending` (the pooled
  subset), so a paged client can label the list without walking every page.
- **`/v1/status` separates issuance from fees.** `NodeStatus.minted_subsidy`
  counts the genesis premine and block subsidies only; `minted` still counts
  every native coinbase output, so the difference is the fee total paid to
  miners. The counter is cached by tip hash and recomputed after a reorg.

### Fixed

- **The Games header no longer calls the page size the game count.** The
  explorer labels the list with the node's `total` and `pending` counts, so a
  105-game chain reads "105 games" instead of "25 games" on every page.
- **The Overview token section shows one row per token.** It is titled
  **Tokens**, lists standard and Chess960 separately, and reports each token's
  variant, PGN time control, ticker, fee-excluded total minted, current block
  reward and current difficulty.

## [0.36.0] - 2026-11-20

### Changed

- **The native token's ticker is `ZQWX`.** The consensus asset's `symbol` and
  `display_name`, the API's `give_asset` constant, the genesis premine asset
  alias and every fee, balance, cap, pool, order, bridge and UI string that
  names the coin now say `ZQWX` instead of `SCCP`. Software and network
  identity is unchanged: the Python package and CLI (`sccp`), the npm package,
  the `SCCP_*` environment variables, the address HRPs (`sccp1…`, `sccpt1…`),
  the `sccp/v1/...` signature domains and the `sccp` hostnames and paths. A
  client that still spells the old symbol — a genesis allocation with
  `"asset": "SCCP"`, or a bridge order signed with `give_asset: "SCCP"` — is
  rejected; regenerate the genesis document from
  `genesis/mainnet-premine.json` or re-sign the order.

## [0.35.0] - 2026-11-20

### Added

- **Chess rulesets are pluggable.** `sccp.chess.rulesets` is now the registry
  for a variant's PGN `Rules` tag, `Variant` header, start-position validation,
  board class, optional beacon-selected start and opening-book policy. The
  built-in `standard` and `chess960` entries preserve the existing networks, and
  a future token can register another ruleset without changing the PGN verifier,
  relay or miner.
- **Each variant token declares its own clock.** `VariantParams` carries
  `time_control_initial_ms` and `time_control_increment_ms`; certificates,
  PGNs, clock evidence, timeout claims, relay matches and both miner paths now
  use the token's declared control instead of a network-wide 10+0 constant.
  Supplying a custom `standard` variant can override the standard token's clock.
  Existing `testnet`, `devnet` and `mainnet` parameters and their 10+0 behavior
  are unchanged.

## [0.34.0] - 2026-11-20

### Added

- **A miner submits timeout claims by default.** When a timed match ends on the
  clock and the miner trusts the witness keys, `sccp miner run --node ...` now
  signs a bonded `timeout_claim` transaction, sends it with the next free nonce
  (shared with availability/reveal), and re-checks it until the node reports it
  in a block. Once included, the miner queues the matching `time_forfeit` proof
  that finalises the claim after its dispute window. Claims dropped by the node
  are rebuilt with a fresh nonce. `--no-submit-timeout-claims` keeps the old
  in-memory-only behavior. The testnet Compose stack and its synthetic miners
  spell the flag explicitly.

### Changed

- **The dashboard names the timeout penalty.** The **Burned** stat now reads
  "removed by miner timeout penalty" instead of "removed by slashing". The
  native counter itself is unchanged and still includes both timeout stall
  slashes and clock-witness bond slashes.

## [0.33.0] - 2026-11-20

### Added

- **The explorer reports how much ZQWX slashing has burned.** `State.burned`
  keeps the exact native total destroyed by timeout stall slashes and
  clock-witness bond slashes, including the integer-division dust that never
  reaches an account. `GET /v1/status` exposes it as `burned`, and the dashboard
  shows a **Burned** stat in ZQWX. The counter is persisted in snapshots but is
  not part of `state_root`, so it changes no consensus root; a snapshot written
  before the field restores it as zero.
- **Whitepaper drift now fails a test.** `tests/unit/test_whitepaper_coverage.py`
  compares the whitepaper's transaction table and `PROTOCOL.md` section 10.2
  against `TxType`, both API tables against `tests/fixtures/openapi.json` in both
  directions, the header version against `sccp.version`, the Chess960 schedule,
  `dex_fee_bps` and the per-network bridge parameters against `config.py` and
  `bridge/config.py`, and the stall slash's 10% price and its 50/30/20 split
  against `chain/timeout.py` in all three places that state them. Mutating any of
  them fails the file.

### Changed

- **The whitepaper describes the chain that exists.** It still showed an
  eleven-type transaction table, seventeen routes and no mention of variants,
  the DEX or the bridge — all of which shipped in 0.24.0. Section 13.2 now lists
  all eighteen transaction types, including `transfer`'s optional `asset`;
  13.6–13.8 are new, covering per-variant issuance and per-variant pairing, the
  constant-product pools (committed reserves, `min_amount_out` as the only bound,
  no deadline) and the two-leg ETH bridge (per-network chain ids, confirmations
  and margins above `reorg_depth`, and why the order book is off consensus);
  15.2 lists every route the node serves; and 4.1, 16.1, 17.1, 18.9, 19 and 20
  were swept with them. `PROTOCOL.md` gained the `variant` field on `register`,
  the `htlc:` leaves `state_root` commits, `htlcs` in the snapshot key list, and
  the two `/v1/faucet` rows its route table was missing.

### Fixed

- **A wedged mirror is a memory problem, and the runbook says so.** The mirror VM
  has 1 GB and no swap, and its stack sits at roughly 930 MB of the 969 the
  kernel sees. When it runs out, the kernel keeps completing TCP handshakes from
  the accept queue while userland never runs: `ssh-keyscan` reads no banner,
  `https://mirror.proofofchess.com` times out, the instance still reports
  `RUNNING`, and the serial console is all failed container health checks — which
  is how `deploy-edge.yml` failed with "no host key" against an address that
  answers `nc`. `deploy/edge/README.md` now gives it a swap file,
  `MIRROR_OUTAGE.md` case 1 recognises the symptom and the reboot, and
  `GCP_RESOURCE_SETUP.md` says the setting belongs to the VM.
- **The mirror deploy finds a route instead of asking for one.** The mirror has no
  public 22 by design, so `vars.EDGE_SSH_PROXY_JUMP=1` was the only route a
  GitHub-hosted runner had — and leaving it unset produced a run that scanned a
  filtered address and failed on a variable the operator had never configured.
  The step now tries the jump through `vars.TESTNET_DEPLOY_HOST` and falls back to
  a direct scan (`EDGE_SSH_PROXY_JUMP=1`/`0` force one route), the `Host edge`
  block takes the resolved route rather than the raw flag, the log says which
  route answered, and the jump hop authenticates to the primary with
  `TESTNET_SSH_KEY` instead of reusing the mirror's key — one `IdentityFile` for
  both hosts made the hop impossible whenever the two keys differed, which is the
  arrangement this repository ships. A key that never authenticated used to fail
  as a bare `scp` two steps later; a refused key, a wrong route and a host that
  accepts TCP but never answers are now told apart.
- **The mirror deploy says why its SSH step failed.** `deploy-edge.yml` ended the
  step on an unguarded `ssh-keyscan`, so a mirror with no route from the runner
  failed the job at ssh-keyscan's five-second timeout with "exit code 1" and no
  other text — which reads like a broken workflow rather than a missing variable.
  Every probe now reports through `::error::` and names the setting to fix
  (`EDGE_DEPLOY_HOST` shape, `EDGE_SSH_PROXY_JUMP`, `TESTNET_DEPLOY_HOST`), the
  jump path refuses to run without a jump host, a mirror pinned in
  `EDGE_KNOWN_HOSTS` skips the probe instead of demanding a route, and
  `BatchMode`/`ConnectTimeout` stop a passphrase prompt or a dropped SYN from
  holding the job open. The smoke test's genesis and read-only assertions name
  which claim failed instead of exiting on a bare `[ … ]`.

## [0.32.0] - 2026-11-20

### Changed

- **Games run 10+0 instead of 30+0.** `FIXED_TIME_CONTROL` is 600,000 ms and
  `TIME_CONTROL_TAG` is `600+0`, so the protocol's single time control, the PGN
  header, the web verifier and the synthetic miner's slow-move pacing all agree.
  A game now lasts at most ten minutes per seat; a seat that runs out is flagged
  and settled exactly as before. The apex landing page, the operator runbooks and
  the deploy notes were swept with it: the traffic fleet's deliberate forfeit now
  takes about ten minutes rather than half an hour, and
  `tests/unit/test_landing_page.py` reads the clock and the testnet block target
  out of the library so the hero stats cannot drift again.
- **Prose built on the old 60-second block time is gone.** The web README's
  `--mine` advice, three deploy wait-budget docstrings, the bootstrap window
  arithmetic (18 blocks is nine minutes at 30 s, not 19) and the mirror page's
  "thousands of blocks an hour" are corrected. `tests/unit/test_docs_block_pacing.py`
  re-derives the bootstrap windows from the deploy modules and bans the retired
  phrasings, so the next drift fails a test instead of shipping.
- **A stalled clock costs the staller 10% of its miner bond.** `apply_stall_slash`
  charges `STALL_SLASH_BPS` (1,000) of the bond of the seat named in the claim —
  bond first, then balance, so unregistering does not escape it — and splits it
  50/30/20 between the claimant, the epoch's witnessing quorum and a burn that is
  applied by not crediting it. A claim carries `slashed`, so re-finalising the
  same claim cannot charge twice, and a claim that names no account is rejected.
- **The relay refuses to pair when the epoch has too few witnesses.**
  `matchmaker run --node` reads `NodeStatus.witnesses` on every epoch poll and
  compares it with `clock_witness_quorum`; a *known* count below quorum makes
  `open_round()` refuse with a reason that names the shortfall, so a round cannot
  start that nobody could ever flag. An unknown count (an older node that does
  not publish the field) still pairs, and `--allow-unwitnessed-rounds` is the
  devnet escape hatch: `deploy/bootstrap_devnet_stack.py` writes
  `require_witnesses: false` into its generated `relay.json` because the devnet
  runs no witness service.
- **Mainnet's premine is one basis point instead of ten percent.**
  `genesis/mainnet-premine.json` now holds a single `sccp-bootstrap` tranche of
  1 basis point — 2,100 ZQWX — with no variant tranches, and
  `scripts/make_genesis.py` pins the manifest total to exactly that. Every C960
  in existence is therefore mined. `genesis/mainnet.json` and
  `MAINNET.genesis_hash` were regenerated
  (`7339dc6f84f80e78f4694246deb9733f93fd22b855ece60a80d0a2bdb087c547`).

### Added

- **The node's HTTP API documents itself at `/docs`.** FastAPI already generated
  a schema, but nothing pointed at it, nothing described it and no test noticed
  if it disappeared. The app now carries a landing-page description that names
  the error mapping (400 rejected, 404 unknown, 429 rate-limited, 202 orphan
  block), its 33 operations are grouped into five Swagger sections -- node,
  chain, ledger, chess, DeFi -- and `tests/unit/test_api.py` pins that `/docs`,
  `/redoc` and `/openapi.json` are served (including with the explorer mounted at
  `/`), that every registered route appears in the schema with a group, and that
  a docstring or a re-grouped route still leaves `tests/fixtures/openapi.json`
  untouched. The pinned contract now ignores `tags` for the same reason it
  already ignored summaries and descriptions: grouping is documentation, a field
  or status code is not. The README links the hosted page
  (`http://app.proofofchess.com:8645/docs`, or
  `https://mirror.proofofchess.com/docs` over TLS) beside the public testnet,
  and says why `https://app.proofofchess.com/docs` is the explorer instead.

## [0.31.0] - 2026-11-19

### Changed

- **Testnet confirms transactions in 30 s instead of 60 s without adding
  infrastructure.** `TESTNET.target_block_seconds` halves, the compose settler
  paces at 30 s with a 1 s poll, and the block-denominated windows that protect
  liveness double with it (`claim_window`, `mempool_ttl_blocks`,
  `snapshot_interval`), so a proof, a pending transaction and a snapshot keep
  their previous wall-clock lifetime. Epochs stay five blocks, so bootstrap
  heights, rosters and relay rounds are unchanged. The retarget reads
  `target_block_seconds`, so an existing testnet volume must be rebuilt from a
  fresh data directory rather than replayed under the new schedule.
- **The mempool no longer scans the whole pool to admit a transaction, and no
  longer re-verifies every PQ signature on every block.** An explicit `(sender, nonce)`
  index replaces the scan, and a re-base or selection pass reuses the signature
  check performed at admission for the same immutable txid. Block validation
  still runs the full checklist from scratch; a corrupted signature is rejected
  by `connect_block` even when it was admitted. A 400-transaction pool re-bases
  in ~70-85 ms instead of ~380 ms, and selecting 95 transactions drops from
  ~360 ms to ~11-15 ms in a 400-transaction benchmark.
- **The documentation is split by tense: `docs/setup/` builds it, `docs/operations/`
  repairs it.** The six pages that make something exist — `RUN_A_DEVNET.md`,
  `RUN_A_TESTNET_MINER.md`, `TESTNET_DEPLOYMENT.md`, `GCP_RESOURCE_SETUP.md`,
  `EXPLORER_DEPLOYMENT.md` and `DOMAIN_MIGRATION.md` — moved from
  `docs/operations/` to `docs/setup/` with their links rewritten. `RUNBOOK.md`
  stayed at its old path, because it is already an operating document and every
  reference to it keeps working.

### Added

- **An operations folder written for the day after the deploy.** `docs/operations/`
  now holds only pages that start from a symptom, each with the same five sections:
  how to identify the fault, which sub-case it is, what to do now, what to do so it
  does not recur, and how to prove the fix. `README.md` is the index: what is
  running and what it costs to lose, a severity model (SEV1 consensus to SEV4
  cosmetic), the five commands of a first triage, and two lists that matter more
  than the rest — the actions that are always safe, and the ones that turn an
  outage into data loss (`down -v` on the primary wipes `stack`, which is every key
  on the network).
- **`INCIDENT_RESPONSE.md`**: declare, roles, the six-step order of operations,
  the rollback-versus-reset distinction this repository forces on an operator, a
  change freeze during SEV1, comms templates and a postmortem outline.
- **Eight scenario runbooks**, grounded in this deployment's real commands:
  `PRIMARY_DOWN.md` (the instance/SSH/Docker/container ladder and curl exit codes),
  `CHAIN_STALLED.md` (a block needs a decisive game — draws mint nothing — plus the
  difficulty squeeze, rejected proofs, a node without `--mine`, and the
  genesis-versus-block-1 test that separates a stale mirror from a fork),
  `DATA_LOSS.md` (`chain.sqlite` cases, WAL-safe backups, restoring as the `sccp`
  user, rebuilding from the mirror as a peer, and why the testnet's derivable
  `stack` is a mainnet defect), `TLS_AND_DNS.md` (HTTP-01 needs port 80 forever,
  the first-issue `tlsv1 alert` that is not a fault, ACME rate limits),
  `DEPLOY_FAILURES.md` (where each workflow fails, "a green run is not a deploy",
  three rollbacks of which two are safe), `MIRROR_OUTAGE.md` (rebuild the replica;
  it owns nothing), `FAUCET_AND_KEYS.md` (the published policy document, refilling,
  the key inventory, contain-rotate-verify) and `SECURITY_INCIDENT.md` (the
  exposed-surface table, containment before diagnosis, abuse and volumetric paths).

### Fixed

- **A payload that canonical JSON cannot encode is now a typed rejection at every
  step of the transaction and block checklists.** A float, an out-of-range integer
  or a string carrying a surrogate code point escaped `validate_transaction`,
  `apply_block_body` and mempool admission as a bare `SerializationError` -- and a
  surrogate escaped as an unhandled `UnicodeEncodeError`, which is a 500 from
  `POST /v1/tx`. The canonical walk now refuses surrogate code points outright, a
  transaction reports `TxFailure.SCHEMA`, a block `BlockFailure.SCHEMA` and
  admission a `MempoolError`, so a hostile payload gets the same 400 as any other
  invalid one. A payload mutated into such a value after admission is dropped by
  the existing txid guard instead of aborting a selection pass or a re-base.
- **`scripts/play_miner.py` no longer calls the opponent's first reply a book
  ply.** The announcement read the relay's move list, so a reply that landed
  between joining and the first prompt was printed under "certified book plies:
  no clock, no receipts, not your moves" -- the opposite of what a receipted
  move is -- and the line changed depending on how fast the client looked. It
  now prints the certificate's `opening.moves` (six plies of the devnet book,
  for the solo table's beacon) and reports any earlier replies separately as
  `opponent played`. `test_the_certified_opening_is_announced_before_the_first_prompt`
  compares against the certificate instead of a snapshot taken after the engine
  had already moved, which is what made it fail at random on Python 3.12 only,
  and a second test pins the pre-played-reply case.

## [0.30.0] - 2026-11-18


### Added

- **The testnet runs clock witnesses, and a flagged game becomes a bonded
  claim.** The relay is clock witness 1 (it signs a receipt for every move it
  accepts), and two more witnesses (`witness-2`, `witness-3`) poll the relay,
  re-run the protocol's clock verifier over those receipts and publish a bundle
  they signed themselves. The testnet quorum is one, so any single witness can
  settle a timeout, and three is the smallest set in which two conflicting
  signatures can even exist for `slash_evidence` to punish. Without the keys a
  flagged game had nothing to verify against, so the whole timeout path was dead
  on the deployment.
- **Two extra miners with fixed roles ride along with the traffic bot.**
  `synthetic-miner-1` is deliberately slow (110 s per move) so its 30+0 clock
  really runs out, and `synthetic-miner-2` plays GNU Chess from
  `/usr/games/gnuchess` so the roster is not one engine six times. They are
  children of the `traffic` container, budgeted by `host_capacity` against the
  host and kept online (`--no-extra-miner-churn`) so their identities are stable
  from round to round.
- **A deploy gate that proves both seats on every merge.** The traffic bot
  publishes what it seated to `/stack/synthetic-fleet.json`;
  `deploy/check_testnet_stack.py` grew `--fleet`, `--fleet-only`,
  `--expect-seats` and `--expect-roles`, and the deploy workflow runs it inside
  the traffic container as "Verify the two extra seats". `docker compose ps`
  cannot see these processes, so before this a deploy that failed to seat one
  looked exactly like one that worked.
- **The read-only mirror is documented end to end** (`deploy/edge`): a Caddy
  front end over a replica node, 80/443 only, SSH over IAP, and what to watch
  when its height falls behind.

### Changed

- **The seat check says what it is waiting for instead of going quiet.** It
  prints the report's own phase and seat count every 30 s, fails at once on a
  cause waiting cannot clear (a host budget below the two seats, or a missing
  engine binary), and names the chain when the seats are still registering --
  their grants are transactions, so a chain that has stopped producing blocks is
  what "still seating" means. The step's budget is 30 minutes.
- The fleet's report is published before the first seat is registered (and at
  generator start-up), so a seat that never confirms still leaves a readable
  report saying so.

### Fixed

- **A fresh deploy no longer sits at height 19 for ~19 minutes.** The bootstrap
  stamped its blocks walking forward at one block per `target_block_seconds` from
  the wall clock, which put the last bootstrap block a full window into the
  future; the node's settler paces itself with
  `clock() - tip_timestamp >= mine_interval`, so it could not build the first
  real block until the wall clock had caught up. The window is now backdated to
  end at the clock, so spacing is unchanged and the first post-bootstrap block
  lands within one block interval. On a fresh chain that stall also held every
  registration in the mempool, which is what left the new seat gate waiting.

## [0.29.0] - 2026-11-18

### Added

- **A keyfile can be opened straight from the computer.** **Open a keyfile** in
  `#/wallet` now offers **Choose a file…** next to the paste field, so the file
  `sccp wallet new` wrote (`sccp-<address>.key`) goes into the form without being
  opened in an editor and copied by hand. The file is read in the tab and never
  uploaded, the picker is filtered to keyfiles and text, a dismissed dialog leaves
  the panel untouched, and an empty or multi-megabyte selection is refused by name
  before any decrypt is attempted.
- **The testnet notebook charts the bridge and the DEX.** `analysis/testnet_stats.ipynb`
  now reads the HTLC and pool transaction types the traffic bot emits: one panel covers
  lock, claim and refund lifecycles, another covers pool creation, liquidity changes and
  swaps with the ZQWX named in each payload, and the closing snapshot counts both.
- **The wallet's history rows copy what they name.** Every row in `#/wallet/history`
  has a copy button for its txid and one for the address on the other side (the pool id
  on a swap), so a hash or an address leaves the page without selecting text by hand.
  The pending rows above the scan get the same two buttons.

### Changed

- **The docs are grouped by task.** `docs/` is now three folders plus an index:
  `design/` (protocol, whitepaper, big picture, threat model, implementation
  plan), `guides/` (install, wallet, transfers, play/export, explorer,
  bridge/DEX) and `operations/` (devnet, miner, runbook, deployment, GCP setup,
  explorer deploy, domain migration). `docs/README.md` lists every page by what
  it is for and marks `PROTOCOL.md` as the normative one. The install block that
  four pages repeated now lives once in `docs/guides/INSTALL.md`, the see-also
  footers point at the index instead of restating it, and the root README, the
  landing-page footer and every code comment that names a document were updated
  to the new paths.

### Fixed

- **A swap shows up in the wallet's history.** The tab read `payload.amount`, which a
  `swap` does not have — it names its sides `amount_in` and `asset_in` — so the row
  read `-` and the coins the pool paid appeared in no row at all. One swap is now one
  row with both legs: the exact input, the asset the pool paid out (a pool's pair is
  hashed into its id, so today's `/v1/pools` answers for a swap mined long ago) and the
  `min_amount_out` floor the chain enforced, because a block keeps the bound and not
  the fill. The IndexedDB cache starts over at version 2, since rows written in the old
  shape can only be repaired by scanning their heights again.
- **The balance reconstruction's drift check can fail again.** It compared the rebuilt
  series with `GET /v1/accounts` *after* shifting the series to match, so it always read
  zero. The gap is now measured before the opening-balance anchor is applied, and the
  reconstruction debits native transfers as well as crediting them, models HTLC escrow
  and release plus the native DEX legs, and pays every transaction's fee.
- **The landing page's chess board is no longer mirrored.** The hero board's
  `repeating-conic-gradient` put the light stop first, which painted the top-left
  square with it, so a8 and h1 — both light on a real board — came out dark. Dark
  first restores "white on the right".
- **The landing footer names the real license.** It credited the MIT license; the
  repository is released into the public domain under the Unlicense (`LICENSE`).

## [0.28.0] - 2026-11-17

### Changed

- **The header no longer shows the chain height.** The top-right corner is down
  to the theme toggle; the number duplicated the "Chain height" figure on the
  dashboard and pushed the header's crowded right edge wider on a phone. The
  overview, the blocks table and `/v1/status` still report the tip height.

### Fixed

- **A Chess960 game shows its moves again.** The explorer printed the PGN into a
  height-capped, horizontally scrolling block, and a horizontal `ScrollView`
  hides its vertical overflow, so a C960 PGN's three extra headers (`FEN`,
  `SetUp`, `Variant`) pushed the movetext past the cap where a standard game's
  only just fit: the page showed the tag pair and none of the game. `CodeBlock`
  now lets the PGN take its natural height on the game and block pages, and any
  block that keeps the cap (a 60-line proof JSON) scrolls vertically as well as
  horizontally, so nothing below the fold is unreachable.

## [0.27.0] - 2026-11-17

### Changed

- **The explorer lost its Live page, and "Elo" is now "Ratings".** `#/live`
  duplicated the Games table with a fresher poll, while `/v1/games` already
  reports each match's termination and settlement height, so the route, its view
  and its section are gone and an old `#/live` bookmark lands on the 404 view.
  The leaderboard and miner pages say "Ratings", which is what the node's
  Glicko-2 projection is called everywhere else. The header's text theme switch
  became a sun/moon icon (`ThemeToggle`), the wallet bar spans the full header
  width instead of stopping at the page column, and the block and game tables
  scroll inside their own box so a wide row never pushes a phone's page sideways.

### Fixed

- **Chess960 miners start again, so C960 games reach the chain.**
  `open_engine(..., chess960=True)` used to pass Stockfish's `UCI_Chess960`
  through `engine.configure`, which python-chess 1.11 refuses ("cannot set
  UCI_Chess960 which is automatically managed") because the library sets that
  option from each position's board itself. `sccp miner run --variant chess960`
  therefore exited at start-up: the relay opened a C960 session per round,
  abandoned each one at ply 0, and only standard games ever minted. The flag now
  only requires the binary to advertise `UCI_Chess960` (raising a clear
  `EngineError` when it does not) and leaves the option to python-chess, and a
  regression test plays a beacon-selected C960 start through a real Stockfish
  (`-m engine`).
- **Chess960 proofs are verified against the Chess960 half of the roster.**
  The proof context built from an epoch record dropped each member's `variant`,
  so every C960 seat was checked as `standard` and the node refused the proof
  ("seat ... is registered for 'standard', not 'chess960'"). The relay settled
  C960 sessions, but the node kept rejecting them and only ZQWX ever minted.
  Both `chain/block.py` and the devnet scripts now carry `member.variant`
  through, and `test_a_chess960_proof_settles_against_a_chess960_roster` drives
  a signed C960 win proof into a mempool built from a C960 epoch record.

## [0.26.0] - 2026-11-17

### Changed

- **The hosted app moved to `https://app.proofofchess.com`, and the apex is now a
  landing page.** The explorer, wallet, Play, DEX and bridge are hash routes
  (`#/`, `#/wallet`, `#/play`, `#/dex`, `#/bridge`) of one bundle instead of five
  subdomains of `chessproofofwork.com`. The node API and relay are still on ports
  8645 and 8646, and the app proxies them as `/v1` and `/relay` on its own origin.
  `https://proofofchess.com/` is a static, JavaScript-free overview that deep-links
  every action to the app. Two Caddy site blocks and two certificates replace the
  five name-based blocks, and the deploy publishes both releases from one commit.
  Old subdomain URLs are not redirected; the cutover and rollback are in
  `docs/setup/DOMAIN_MIGRATION.md`.

## [0.25.0] - 2026-11-16

### Added

- **A 10% ZQWX and 5%-per-variant genesis premine.** Mainnet genesis now
  allocates 2,100,000 ZQWX and 1,050,000 C960. The public tranche addresses and
  basis-point split live in `genesis/mainnet-premine.json`; private keys are not
  committed. Genesis documents are version 2 and allocations can name a variant
  asset, with each asset clamped by its own cap and tracked in `minted_assets`.
  Adding a variant requires its own 500-basis-point tranche before
  `scripts/make_genesis.py` will generate a document. The pinned mainnet and
  testnet hashes changed.
- **Genesis-seeded testnet DEX and bridge state.** Testnet genesis now creates
  the ZQWX/C960 pool (5 coins per side) and a completed 1-ZQWX HTLC before height
  0 is committed, so `GET /v1/pools` and `GET /v1/htlcs` are useful on a fresh
  deployment. `deploy/seed_testnet_demo.py` remains idempotent and reports the
  existing records; it is the fallback creator for a custom chain whose genesis
  does not seed them. The Ethereum leg stays an operator deployment because the
  node holds no Ethereum key.

## [0.24.0] - 2026-11-15

### Added

- **Chess960 games and a C960 reward token.** A miner registers for a variant
  (`register.variant`, standard by default) and `sccp miner run --variant
  chess960` opens Stockfish with `UCI_Chess960=true`. The relay matches within a
  variant, derives one of the 960 start positions from the beacon and match id,
  and puts its Shredder-FEN in the signed certificate, so both seats replay the
  same board. PGN validation requires `Rules "chess960"`, `SetUp`, `Variant` and
  that FEN; a standard PGN cannot be replayed as Chess960. A settled Chess960
  proof mints C960 instead of ZQWX: accounts carry per-asset balances and
  maturity queues, transfers can name an `asset`, and the coinbase pays C960 only
  when the block settled that variant. The game hash, opening hash and signed
  certificate payload add the variant only for non-standard games, so existing
  standard hashes and signatures stay valid.
- **Four miners on the testnet VM: two standard and two Chess960.** `init` now
  writes `miner-1`..`miner-4`, the bootstrap registers each for its variant, and
  the relay opens one match per variant per round. The traffic generator's extra
  miner churn is disabled with `--extra-miners 0`, because the VM is sized for
  the four fixed miners.
- **Explorer and wallet are multi-token and variant-aware.** The games list,
  game/block detail, account page, Elo leaderboard and miner page name each
  game's or miner's variant. The dashboard reports ZQWX and C960 issuance, the
  block list summarises each block's proofs by variant, and transaction pages
  decode an asset transfer. The wallet shows ZQWX and C960 balances separately,
  the Receive tab lists every token one address holds, and Send has a token
  picker with the ZQWX fee shown for every asset. Play can register for either
  variant, draws the certified Chess960 start position (including castling via
  the 960 rules), and builds a proof with the variant's start FEN, hash and
  minimum-ply rule.
- **An on-chain DEX for ZQWX and variant tokens.** `create_pool`,
  `add_liquidity`, `remove_liquidity` and `swap` are consensus transactions;
  pools and their LP share ledgers are committed in `state_root` and served from
  `GET /v1/pools` and `/v1/pools/{id}`. The constant-product curve charges
  `dex_fee_bps` (30 bp by default) to liquidity providers, while every
  transaction still pays its ordinary ZQWX fee. The web DEX quotes locally, signs
  a minimum output into the swap, and offers swap, create-pool and add/remove
  liquidity views with the wallet's position.
- **CLI coverage for the bridge and DEX.** `sccp dex` creates pools, adds and
  removes liquidity, quotes and swaps; `sccp bridge` publishes and inspects
  signed orders, publishes takes, and locks, claims or refunds both the ZQWX
  and ETH legs. The ETH leg uses the node's configured Anvil environment and an
  unlocked JSON-RPC account; the browser Bridge page remains the EIP-1193 path.
  `wallet balance` now prints every variant-token balance as well as ZQWX.
- **A trustless ETH↔ZQWX bridge.** `htlc_lock`, `htlc_claim` and `htlc_refund`
  are consensus transactions; open and closed locks, including the revealed
  preimage, are committed in `state_root` and served from `GET /v1/htlcs` and the
  account view. `contracts/EthHtlc.sol` is the Ethereum leg: no owner, proxy or
  upgrade path, SHA-256 hashlock, and mutually exclusive claim/refund timelocks.
  Signed off-consensus orders (`GET/POST /v1/orders`, `POST
  /v1/orders/{id}/takes`) let a maker sell ZQWX for ETH without a custodian, and
  the web Bridge page runs the four-step flow with a browser Ethereum wallet.
  The environment mapping is fixed: devnet→Anvil `31337`, testnet→Sepolia
  `11155111`, mainnet→Ethereum `1`; `GET /v1/bridge` reports it and the deploy
  script refuses a chain-id mismatch.
- **Play, DEX and Bridge are separate sites.** `play.…#/play`, `dex.…#/dex` and
  `bridge.…#/bridge` join the explorer and wallet names. The hamburger lists all
  five, and Play/DEX/Bridge share
  one wallet session. A status strip under the header shows `Wallet active` with
  the shortened address and a Lock button, or `Wallet inactive` with a link to
  open the wallet. Play moved out of the wallet's tab bar; `#/wallet/play`
  remains an alias for `#/play`.

## [0.23.0] - 2026-11-15

### Added

- **Pagination for the game list.** `GET /v1/games` now takes `limit`,
  `before_height` and `before_game_hash`; the hash is the tie-break when one
  block settles several proofs, so a page boundary inside that block cannot
  repeat or skip a game. The explorer's Games view keeps a stack of cursors and
  offers Older/Newer buttons, and a page after the first stops polling.
- **A Live games page (`#/live`).** It polls the relay for pending and active
  sessions and shows both seats, the side to move, the clocks counting down from
  the relay's last answer, and the epoch. Finished sessions leave the list; the
  settled proof appears on Games once a block includes it.
- **The relay's match list filters by status server-side.** `GET /v1/matches`
  accepts repeatable `status=` parameters (`pending`, `active`, ...), and the
  Live view also filters the response locally so older relays that ignore the
  parameter still show only open sessions.
- **Transactions are searchable in the explorer.** The Blocks search box now
  accepts a txid as well as a height or block hash. Because a block hash and a
  txid are both 32-byte hex, it asks the node for the block first and falls back
  to `GET /v1/transactions/{txid}`; a new `#/transactions/<txid>` page shows
  whether the transaction is pending or mined, its type, height and block, and —
  when the node still holds the block body — its sender, nonce, fee and payload.

### Fixed

- **Play's Register button reports what happened.** A failed registration now
  raises the notice bar instead of appearing to do nothing; the status reloads
  after a successful submit; and a pending transaction disables the chain-action
  buttons until its nonce advances or it leaves the mempool. That stops a second
  click from reusing a spent nonce and being rejected.

### Changed

- **The deploy README explains why a fresh testnet's games are all `0-1`.**
  Both synthetic miners resign at 60 plies; white moves on even plies, so white
  resigns first and black wins every time. It is a deployment policy, not
  scoring or the relay: an odd limit would flip the winner, and only a limit
  that varies per match produces mixed results.

## [0.22.0] - 2026-11-15

### Added

- **The web wallet, at `wallet.chessproofofwork.com`.** `src/web` now opens the
  same hybrid keyfile `sccp wallet new` writes. `lib/keystore.ts` ports scrypt
  (`n = 2^17`, `r = 8`, `p = 1`), AES-256-GCM with the canonical header as
  associated data, and the seed's 24-word BIP-39 backup, all pinned to a vector
  generated by `scripts/make_web_vectors.py`: creating the same wallet in the
  browser reproduces the CLI's document and ciphertext byte for byte, and its
  phrase is the one `wallet export-mnemonic` prints. The page creates a wallet
  (showing the phrase once, before the key can be saved), restores from the 24
  words, opens a pasted keyfile, unlocks with the passphrase, polls the
  account's committed balance and nonce, funds from the faucet on testnet and
  devnet, and signs a `transfer` -- after a review screen that names every field
  the signature covers, plus its txid. The fee is the sender's to choose (default:
  the network minimum, with 2x/5x shortcuts) and the node rejects anything below
  that floor. History is a bounded scan of `/v1/blocks` from the tip, cached per
  account, because the node has no history endpoint; the tab names the heights it
  read instead of implying it read them all. Play moved in with it: the table no
  longer generates a throwaway seat key in the page, it signs with the wallet's
  unlocked account, and the explorer's old `#/play` link resolves to the wallet's
  Play tab. The encrypted document is kept in IndexedDB; the seed exists only
  while unlocked, and an idle timer clears it. `buildTransfer` joins `lib/tx.ts`,
  pinned to the CLI's transfer txid.
- **A hamburger menu in the top-left corner that switches sites.** The explorer
  and the wallet are one bundle served under two names, and the menu is exactly
  two items: Explorer and Wallet. On a hosted build it follows an absolute URL;
  on a dev server it moves by hash, where there is no second name. The wallet is
  its own page with Overview, Play, Send, Receive, Faucet, History and Settings
  tabs, like the explorer's; `#/` lands on its overview under `wallet.` and on the
  dashboard under `explorer.`. A faucet click shows a progress bar until the node
  answers, on both the wallet and the table.
- **Wallet conveniences: copy, refresh, nicknames and pending rows.** Every wallet
  page can copy its address with a button (`CopyButton`, which admits when the
  Clipboard API refuses). The overview has a Refresh button and no longer repeats
  Send/Receive buttons that the tab bar already names. A wallet can be nicknamed
  in Settings, and a recipient can be nicknamed while sending; `lib/contacts.ts`
  keeps those labels in `localStorage`, so History and the overview can name a
  counterparty without any of it entering the keyfile or the chain. A transfer
  the node accepts is written to `lib/pending.ts` and listed on Overview and
  History as pending until the committed nonce passes it, with a notice when it is
  included. The faucet moved to its own tab, so funding is a step with its own
  progress bar instead of a button on two other pages.

### Changed

- **The wallet fills the window, and its notices sit at the bottom of it.** The
  shell's `flex: 1` had no flex parent (`#root` was a plain block), so the page
  stopped above the bottom of the viewport; `#root` is now a flex column. A
  `Snackbar` rendered inside the page scroller positions itself against the
  content, so notices appeared mid-page and scrolled with it; one `NoticeProvider`
  now sits outside the scroll view and every view raises messages through it.
- **Cross-site menu links no longer double the slash.** `crossSiteHref` returns an
  origin with a trailing slash and the hash starts with `#`, so joining them with
  one more slash produced `https://wallet.chessproofofwork.com//#/wallet`.
  `hashUrl()` in `lib/site.ts` joins them, with a test.
- **The hosted testnet moved to `chessproofofwork.com`, in a new Google Cloud
  project.** The deployment keeps its shape -- one VM, nginx and Caddy for the
  explorer, the node on `8645`, the relay on `8646` -- but every public name is
  new: `testnet.chessproofofwork.com` and `explorer.chessproofofwork.com`,
  served from the `chessproofofwork-com` Cloud DNS zone in the project
  `chessproofofwork`. That updates the Caddy site label (which is also the
  Let's Encrypt name), the `TESTNET_PUBLIC_URL` default in
  `deploy-testnet-miners.yml`, the relay fixture in
  `src/web/src/lib/relay.test.ts`, and every `curl`, `--node`, `--peer` and
  `dig` example in `README.md`, `deploy/`, `docs/` and `analysis/`. New
  `docs/setup/DOMAIN_MIGRATION.md` records the cutover in the order it has to run --
  billing and the Compute API, VPC and firewall, static address and VM, DNS
  records, the GitHub variables and the host-key secret, the two deploys,
  verification, rollback, and decommissioning the old VM without deleting the
  project that still hosts two other zones. The new VM was also stripped of its
  service account (`--no-service-account --no-scopes`, after starting life on
  the project default with `roles/editor`) so a container escape cannot mint a
  Google token, and the project carries a $75/month budget alert. No chain state
  moves: a testnet deploy resets the chain, so the new host starts from the
  bootstrap. Entries below keep the names they shipped with.


## [0.19.0] - 2026-11-14

### Added

- **`docs/design/BIG_PICTURE.md`, the plan for a browser wallet, an ETH<->ZQWX bridge
  and a native DEX.** The chain settles games and mints ZQWX, but there is still
  no way to sign from a browser beyond the playable table, nowhere to trade one
  asset for another, and no path between mined coins and ETH. The document plans
  four releases in dependency order. A browser wallet (section 4) ports the
  existing keyfile -- scrypt `n = 2**15`, AES-256-GCM, 24-word BIP-39 backup --
  so the CLI and the tab open each other's files, and adds `buildTransfer` plus
  the transaction builders the later work needs. Protocol v2 (section 5) adds
  multi-asset accounts and per-variant issuance, so each chess variant's token is
  minted only by that variant's settled proofs, with the variant inside the game
  hash domain, per-variant ratings and no `create_asset` transaction at all. The
  native DEX (section 6) is a constant-product pool that clears each block as a
  batch, which keeps the invariant while removing in-block sandwiching. The
  bridge (section 7) is a pair of HTLCs -- `htlc_lock`/`htlc_claim`/`htlc_refund`
  on ZQWX, one minimal `EthHtlc.sol` on Ethereum -- plus a signed,
  off-consensus order book, so an ETH holder can buy ZQWX and a miner can sell
  rewards without a custodian, a peg or a wrapped asset. Every SCCP-side key,
  signature and HTLC claim stays hybrid Ed25519 + ML-DSA-65; the single Solidity
  file runs on the counterparty chain, so the node still has no EVM and no
  `eth_*` endpoint. The document also records the non-goals (no EVM
  compatibility, no permissionless asset issuance, no premine or sale), a
  security checklist per leg, a release train to 1.0.0, and ten open decisions
  with recommendations. `README.md` links to it from the docs tree and the
  operator guides, and the version is bumped to 0.19.0 in `pyproject.toml`,
  `src/sccp/version.py`, `src/web/package.json`, `src/web/package-lock.json`,
  the whitepaper header and the three guides that print a version banner.

## [0.18.0] - 2026-11-14

### Added

- **Synthetic wallet traffic for the hosted testnet.** The stack settled a block a
  minute, but nothing used the chain: `drip_testnet_traffic` refills an empty pool
  with one faucet transfer and never sends a second, so concurrent, varied usage
  went untested. `deploy/synthetic_testnet_traffic.py` runs as a `traffic` service
  beside the miners. It creates its whole pool of ten wallets -- derived from fixed
  seeds -- on startup and funds them in the first cycle; each later cycle picks a
  random 2-10 of them, tops up the ones that are short over `POST /v1/faucet`
  (falling back to the published faucet key once the five-grants-per-client-hour
  budget is spent), waits for the grants to be mined, sends a random 1-10 transfers
  between the wallets, waits for those, then idles 1-5 minutes. Every sender's
  nonce is numbered by the client, because `GET /v1/accounts` reports committed
  state, not the mempool projection -- the same rule the runbook gives an operator
  sending two transactions in a row. The generator waits only for the transactions
  it submitted, never for an empty pool, because `drip` refills one as soon as it
  drains.
  The generator is a service in the same Compose project, not a second workflow like
  the explorer, because its lifetime is the chain's: a deploy runs `down -v` and
  rebuilds from genesis, so a generator that outlived the chain would spend with
  stale nonces and balances. Sends stay inside the wallet pool, so the loop
  circulates its coins and cannot drain the 1,000,000-coin genesis faucet.
  `deploy-testnet-miners.yml` prints the generator's log at the end of a deploy.
- **Bounded container logs.** `docker-compose.yml` applies a 10 MB x 3 `json-file`
  cap to every service. They are `restart: unless-stopped` and can run for weeks
  between deploys, and the new traffic generator logs a line per cycle.
- **`analysis/testnet_stats.ipynb`.** A read-only notebook that charts the live testnet
  from its public JSON API: transactions over time, block intervals (which bound
  confirmation latency, since the chain timestamps blocks and not transactions), the
  count and token distribution of wallets the sampled blocks mention, a stacked area
  chart of the ten traffic wallets' balances, a directed wallet-to-wallet transfer graph
  and a miner graph with the games and the win matrix. The synthetic wallets are derived
  from `deploy/synthetic_testnet_traffic.py`, so the bot's traffic is identifiable on the
  chain. Its balance history is reconstructed from transfers and anchored to
  `GET /v1/accounts`, and the notebook prints the drift, which is zero when the
  reconstruction captured every movement. Fetches are cached under `analysis/cache/`
  (git-ignored); the notebook is a manual tool and is not run by CI. The setup window at
  the bottom of the chain is reported as its own row instead of a data point: block 0's
  timestamp comes from `genesis/testnet.json`, a pinned constant (2023-11-14), and the
  bootstrap blocks up to `bootstrap_end_height` were mined one interval apart from that
  stamp, so the first twenty blocks of a chain deployed today read as 2023. Charting them
  stretched every time axis by three years, turned the first interval into a multi-year
  "confirmation" and divided throughput by the chain's whole age.
- **Miner churn on the hosted testnet, with one weak engine on purpose.**
  `deploy/synthetic_miner_creation.py` derives two extra miners from published
  seeds, funds and re-registers them through the same faucet gateway, and runs one
  at a time as a real `sccp miner run` child, starting or stopping it every cycle
  so registrations, availability and roster changes keep happening.
  `synthetic-miner-1` plays at 16 nodes a move: a deliberately weak engine that
  loses most games and earns nothing, which is what a bad engine looks like on a
  chain that pays only the winner. Capacity is a share of a core (0.5 per miner,
  1 reserved for node and relay), so an `e2-standard-2` seats one extra miner
  instead of none.

### Removed

- **The on-chain quality layer.** It is gone end to end: the `quality_summary`
  field on proofs, the `quality_mode`/`quality_sample_rate`/`challenge_window`
  network parameters, the `challenge` and `panel_vote` transaction types, the
  `State.challenges` registry, `/v1/challenges`, the node's quality sampler,
  `src/sccp/chess/quality.py`, the miner's `--quality-summary` and vote loop, the
  web explorer's challenge and quality surfaces, and
  `deploy/synthetic_quality_events.py` with its test. The
  `resignation_check` hook on `validate_pgn` stays, but no caller in the node
  supplies one, and `resignation_is_hopeless` went with the analyser.
  The reason is recorded in `docs/design/PROTOCOL.md` §9.2, the whitepaper (§12.5,
  §16.7) and the threat model: consensus only ever required the summary's
  *presence*, never validated its contents; panel verdicts were attested rather
  than re-derived; a refundable challenger bond made smearing cheap; the panel's
  diversity fields were never populated; there was no liveness deadline; and
  "lost on purpose" and "lost badly" are the same game record, so a quality
  threshold taxes honest weakness instead of catching collusion. A weak engine is
  already priced out by the win-only reward.
  This is a wire-format change: a chain built by a release that wrote
  `quality_summary` must be rebuilt from genesis, since `WinProof` forbids
  unknown fields. Network parameters are not hashed into `state_root`, so the
  pinned genesis hashes are unchanged.

### Fixed

- **A fresh stack mined its bootstrap blocks in 2023.**
  `deploy/bootstrap_testnet_stack.py` and `deploy/bootstrap_devnet_stack.py` stamped
  every block `tip + target_block_seconds`, chained from the genesis document's pinned
  constant (`1700000000`, 2023-11-14), instead of from the wall clock. A stack deployed
  today therefore started with a full bootstrap window dated two and a half years before
  its first real block: the explorer labelled those blocks "1095d ago" and the analysis
  notebook's time axes spanned 2023-2026, so its throughput read `0.0 tx/hour` and one
  "confirmation" was years long. Both scripts now build at `max(now, tip + target)`.
  A chain already bootstrapped this way keeps its stamps -- they are inside the block
  hashes -- so the notebook reports that window on its own row and keeps it out of the
  time series.
- **The notebook charted a deploy's first hour as the live chain.** `snapshot()`
  cached `GET /v1/blocks` and `GET /v1/games` under a name that named the arguments
  only, and `block_bodies()` cached bodies in one `cache/bodies.json` keyed by height
  alone. Both keys are stable while the data behind them moves: `?limit=` counts back
  from the tip, and a redeploy reuses the pinned genesis, so the same height is a
  different block on the next chain. A run a day after the cache was written drew a
  76-block window from the deploy -- five faucet grants, no transfers -- next to
  balances read live from a chain that had since run hundreds of wallet-to-wallet
  transfers, and the transfer graph looked like the bot had never sent anything. The
  cache still lives under `cache/<genesis-hash>/`, but because the pinned genesis is
  reused by every deploy that path does not distinguish two chains -- so a list snapshot
  now records the tip height *and* tip hash it was taken at, and a cached block body
  records the hash the block list reported for its height. Either is refetched when its
  hash differs, and `block_bodies()` returns exactly the heights asked for instead of
  every body it has ever seen. The transactions table also prints how many transfers had
  a synthetic wallet at both ends, so "funding only" is visible without reading the graph.
- **One slow grant cancelled the whole traffic cycle.** `synthetic_testnet_traffic`
  returned early when any grant in the funding batch had not confirmed, so a cycle
  that funded nine of ten wallets sent no transfers at all -- which is why a freshly
  deployed chain showed five funded wallets and zero wallet-to-wallet traffic. It now
  sends with the coins the pool already holds and reports the grant it lost. The
  key path also retried nothing: the faucet is one account shared with `drip`, whose
  transfer the committed nonce from `GET /v1/accounts` cannot see until a block takes
  it, so numbering from that read collided and failed the cycle with HTTP 400. A
  collision is now retried until the block that frees the nonce or `--wait-seconds`
  runs out.

## [0.17.1] - 2026-11-13

### Fixed

- **The two-miner testnet stack would not boot.** `docker-compose.yml` still named
  a version-0 address as the node's `--miner-address`. `node run` validates that
  option before it binds the port and exits with status 2, so `node` was never
  healthy, every service waiting on it was skipped, and the redeploy workflow
  failed on `container ... is unhealthy` with nothing listening. The value is now
  stack miner-1's version-1 address, the same one the `init` container writes, and
  `tests/unit/test_deploy_compose.py` pins the two together — plus
  `tests/unit/test_docs_addresses.py`, which parses every address the guides quote
  and is how five stale examples turned up (`SEND_COINS`, `OPEN_A_WALLET`,
  `CREATE_A_TESTNET_WALLET`, `RUN_A_TESTNET_MINER`). A clean `docker compose up`
  now comes up healthy and settles proofs.

### Changed

- **Failure output and runbook for a stack that will not boot.** The redeploy
  workflow's `Show service state` step now runs `docker compose ps -a` and dumps
  `init`, `node`, `relay` and `bootstrap` logs; `node` was absent from that dump
  even though its log is the one that explains a boot failure.
  `docs/operations/RUNBOOK.md` gained a "The stack will not start" section that separates an
  exit-2 address validation error from a chain problem, and its health checklist
  no longer pins the relay's epoch to 3 (the epoch follows the node: 4 once the
  first post-bootstrap block settles).

## [0.17.0] - 2026-11-13

### Added

- **Non-interactive restore**: `sccp wallet import-mnemonic --mnemonic-file
  <path>` reads the 24 words from a `0600` file instead of the hidden prompt,
  which reads the controlling terminal and so cannot be fed from a pipe, a
  container entrypoint or a provisioning script. The file's permission bits are
  checked exactly like `--passphrase-file` (group or other bits are refused with
  the `chmod 600` fix), whitespace is normalised so a wrapped phrase or a file
  written by `wallet export-mnemonic` reads the same, and an empty or missing
  file is an error rather than a fallback to the prompt. The prompt is still the
  default when the flag is absent.
- **`sccp miner availability` prints the reveal deadline.** The commit ends with
  `reveal by tip N (block N+1 is the last of epoch N-1), or the commitment is
  void`, and `--json` carries `reveal_by_tip`. A missed window already burned the
  nonce and left the epoch unmatchable for that miner; the rule
  (`reveal_deadline_tip` in `sccp/chain/state.py`, derived from the validator's
  `epoch(block) + 1`) is now visible where the commitment is made instead of
  only in the consensus source and the troubleshooting table.
- **A devnet stack beside the testnet one.** `deploy/init_devnet_stack.py` writes
  two deterministic devnet keyfiles, one availability secret each, a passphrase
  file and `stack.json`. `deploy/bootstrap_devnet_stack.py` then builds the three
  bootstrap blocks (fund, register, commit, reveal) with the same
  `BlockBuilder` a miner uses, writes `chain.sqlite` **without a running node**,
  and derives the relay config — beacon and roster — from the epoch the chain
  implies. Availability is committed two epochs ahead and only a reveal makes an
  epoch matchable, so a host with no chain cannot bootstrap a relay roster at
  all; this does it once, offline, and `--fresh` rebuilds the chain without
  touching the keys. The devnet bootstrap window is consensus-defined, so the
  chain stops at height 3 and epoch 3 is matchable as soon as a node opens it.

### Changed

**One signature scheme.** The protocol, the ledger, the relay, the CLI and the
web bundle now have exactly one identity: hybrid Ed25519 + ML-DSA-65. The
optional dual-path feature is gone rather than deprecated, because every
`if scheme == ...` branch is a seam an attacker can aim at. This is a wire-format
break: addresses, keyfiles, transactions, certificates, results, evidence and
every fixture are regenerated. Nodes from before this change cannot interoperate
with nodes after it, and there is no migration path other than recreating
keyfiles from their 24-word phrase. Nothing had been deployed beyond a private
testnet, so the rewrite is cheaper than carrying two schemes forever.

- **Addresses** are version-1 programs over the full 32-byte digest of the
  hybrid key blob (`H("sccp/v1/address", {algorithm, network, public_key})`).
  Version 0 and its truncated hash are removed; a 21-byte program no longer
  parses.
- **Keyfiles** are `version: 2` with `"scheme": "ed25519-mldsa65"`, always, at
  scrypt `N = 2**17`. Version-1 documents and classical schemes are refused.
  `--scheme` no longer exists (`wallet new --scheme …` exits 2).
- **Transactions** are always signed by the hybrid blob (6748 hex). The
  `TxSignatureHex` / `HybridSignatureHex` unions, the key-length scheme dispatch
  and the classical `resolve_public_key` path are removed.
- **Certificates and results** are hybrid-signed, so a quantum attacker cannot
  impersonate a seat or forge a settled result. `GameResult` and `WinProof` carry
  `move_commitment`.
- **New: stream commitments** (`sccp/protocol/commitments.py`, section 8.5). The
  move stream folds into a 32-byte root, hybrid-signed once inside the result;
  refused-checkmate evidence is a compact `MoveEvidence` (plies + witness
  checkpoint) instead of a tuple of signed moves.
- **New: clock checkpoints and a bounded evidence window.**
  `ClockEvidence.receipts` is now at most `CLOCK_EVIDENCE_PLIES = 64`
  consecutive receipts ending at the flag, anchored by the first receipt's
  absolute clocks, plus a witness-quorum hybrid `StreamCheckpoint` over the
  window and the flag. The chain-level `timeout_claim` validator verifies the
  root and the quorum, so a forged Ed25519 receipt cannot open a claim.
- **Caps**: `max_tx_bytes` rises from 65 536 to 131 072. A 400-ply
  `timeout_claim` overflowed the old cap with Ed25519 signatures alone; the
  window fixes the size, and 128 KiB leaves room for a larger quorum. See
  section 12.5 for the budget table.
- **Fail-closed startup**: `require_pq()` is called by the node, miner, relay and
  devnet, so a build without an ML-DSA provider refuses to run instead of
  rejecting every transaction it sees.
- **CLI**: `wallet sign-result --payload <hex>` signs a canonical result payload
  produced by the web tab, and miner/witness commands accept the same keyfile as
  everything else (the "a hybrid keyfile cannot mine" guard is gone).
- **Web**: `bech32.ts` encodes version-1 programs; `keys.ts` derives addresses
  from the hybrid blob, adds ML-DSA-65 through `@noble/post-quantum`, and signs
  the hybrid blob (`hybridSign`/`hybridSignDomain`, verified against Python's
  signatures and key generation); `commitment.ts` reproduces the fold;
  `tx.ts` signs transactions with both halves; `certificate.ts` hybrid-signs
  start signatures; `verify.ts` runs the certificate and result signature rules
  with that verifier instead of reporting them as *skipped*. `vectors.json`
  regenerated with the new addresses, the hybrid public key and commitment
  vectors (hybrid signatures are hedged, so they are verified rather than
  compared). `App.tsx` wraps the route in an error boundary, so a view that
  throws while rendering shows its error where the view would be instead of
  unmounting the shell and leaving a blank page.
- **Genesis** documents and the pinned hashes are regenerated for all three
  networks (hybrid faucet keys).
- **Tests**: 1004 Python tests, the adversarial suite and 74 vitest cases updated
  to the one-scheme invariants; `tests/unit/test_pq.py` is rewritten as the
  acceptance suite (`ADDRESS_VERSION == 1`, hybrid-only transactions and
  keyfiles, no `SCHEMES`/`SigningKey`/`ADDRESS_PQ`, `--scheme` gone),
  `tests/unit/test_commitments.py` pins the fold, and
  `tests/unit/test_tx_budget.py` measures the largest transaction and the
  unwindowed overflow it replaces.

### Fixed

- **The hand-play tab's black screen.** `#/play` derived its address from a
  32-byte Ed25519 key, which the version-1 `addressFor` correctly refuses; the
  throw happened during the first render, and with no error boundary React
  unmounted the whole tree, so the page went blank instead of reporting it. The
  tab now derives the full hybrid account, and `App.tsx` catches a throwing view
  so this class of bug shows a message inside the shell.
- A mempool selection bug: a transaction whose funding transfer had not yet been
  applied was dropped instead of deferred, so which transactions made it into a
  block depended on address sort order. The pool now defers a sender and retries
  it after other senders make progress.
- The latent `clock_evidence` overflow described above.

## [0.16.0] - 2026-11-13

Hybrid post-quantum signing for wallets, addresses and transactions. A wallet may
now hold an Ed25519 + ML-DSA-65 keypair whose spend needs both signatures. Ed25519
addresses, version-1 keyfiles, Ed25519 transactions, genesis and the web vectors
are unchanged byte for byte, and a node that never sees a hybrid signature stores
exactly the state it stored before.

*Superseded by the one-scheme rewrite above: that release kept both schemes side
by side, and this one removes the classical path entirely.*

### Added

- `sccp/crypto/pq.py`: hybrid Ed25519 + ML-DSA-65 keys (`generate_hybrid_keypair`,
  `hybrid_keypair_from_seed`, `hybrid_sign`, `hybrid_verify`) using the `cryptography`
  50 ML-DSA implementation behind its backend gate. Key and signature layouts are
  self-describing: `0x01 || ed25519 || mldsa65` for a 1985-byte public key and a
  3374-byte signature. One 32-byte master seed derives both halves through
  HMAC-SHA-256 labels, so a mnemonic backs up both. Key generation raises
  `PQUnavailableError` when the OpenSSL build exposes no ML-DSA provider, and
  verification fails closed.
- Version-1 bech32 addresses (`HYBRID_ADDRESS_VERSION`): a 33-byte program over
  the *full* 32-byte digest of `{"network", "algorithm", "public_key"}` under the
  `sccp/v1/address-pq` domain. Truncating to 20 bytes would lose to Grover's
  quadratic speedup, so hybrid addresses keep every bit. `decode_address` reports
  the version and `validate_address` accepts both.
- Scheme-aware transactions: `signature` is either 128 hex (Ed25519) or 6748 hex
  (`0x01 || ed25519_sig || mldsa65_sig`), and the sender's stored public key is
  either 64 or 3970 hex. The address version pins the scheme, so a hybrid
  signature for a version-0 address (or a classical one for version 1) fails the
  same check as a forged signature, and a `signature` string of any other
  length is a `schema` error. Both halves sign
  `sha256("sccp/v1/pq-hybrid" || 0x00 || txid)` with the FIPS 204 context
  `sccp/v1/hybrid-ed25519-mldsa65`.
- Version-2 keyfiles (`sccp/crypto/wallet.py`): `--scheme ed25519-mldsa65` writes
  a file with a `scheme` field, the hybrid public key and a password-derived key
  at scrypt `N = 2**17`, and requires a 12-character passphrase. Version-1 files
  keep their stored parameters and load unchanged; old readers reject version 2
  instead of misreading it. `wallet new`, `wallet import-mnemonic` and
  `miner`/witness signing share the same keyfile plumbing (`wallet/service.py`),
  and `wallet address --json` now reports `scheme`.
- CLI: `--scheme {ed25519,ed25519-mldsa65}` and `--kdf-n` on `wallet new` and
  `wallet import-mnemonic`; an unknown scheme exits `2`. Miner and witness
  commands refuse a hybrid keyfile with a message naming the Ed25519-only
  messages rather than signing a transcript that consensus cannot verify.
  `wallet export-mnemonic --json` now carries `scheme`, since the phrase itself
  is only the 32-byte seed.
- `src/web/src/lib`: the browser bundle stays Ed25519-only. `bech32.ts` exports
  `HYBRID_ADDRESS_VERSION` and refuses to encode a version-1 program with a
  message pointing at the CLI wallet, and `tx.ts` exports
  `isHybridSignatureHex` plus `HYBRID_SIGNATURE_HEX_LENGTH` so a viewer can label
  a 6748-hex signature instead of treating it as malformed. `vectors.json` is
  regenerated byte for byte.
- `tests/unit/test_pq.py`: signature and keypair round trips, version-1 address
  round trip and classical-key rejection, a hybrid spend moving funds, first-use
  key reveal, cross-scheme spend rejection, scheme-tagged signature sizes,
  keyfile and mnemonic round trips, unchanged version-1 keyfile, the long-passphrase
  rule and the header/address mismatch guard.
- `docs/design/PROTOCOL.md` section 10.5 and `docs/design/WHITEPAPER.md` section 6.5 document
  the layouts, the address version and the deliberately narrow scope;
  `docs/design/THREAT_MODEL.md` gains a quantum adversary, an attack row and a residual
  risk, and `docs/guides/OPEN_A_WALLET.md` a post-quantum wallet walkthrough.

### Changed

- `sign`/`verify` on a transaction dispatch on the address version and signature
  length instead of assuming Ed25519, and the ledger stores the classical half of
  a hybrid key in the paths that only need Ed25519 (transcripts, clock receipts,
  roster) while keeping the full blob for the balance check.
- `docs/design/WHITEPAPER.md` component and residual-risk tables now name hybrid keys.

### Security

- A node built against an OpenSSL without ML-DSA rejects hybrid spends (fail
  closed) rather than accepting the Ed25519 half alone.
- The scope stays narrow on purpose: match certificates, signed moves, clock
  receipts, win proofs and the relay roster are Ed25519-only, so a hybrid keyfile
  protects funds and bonds but cannot be a miner or witness identity yet.

## [0.15.0] - 2026-11-13

A minor release: the chain gets a scoreboard and a home. Derived Elo ratings turn
settled games into a leaderboard and a per-miner history without adding a byte of
consensus state, the node serves the PGN behind a settlement proof, and the
explorer is published over HTTPS by its own workflow. Two fork-choice rules
tighten at the same time: chess work is credited only to blocks that carry it,
and a proofless block must carry exactly one transaction.

### Added

- Derived miner ratings: `GET /v1/ratings` and `GET /v1/ratings/{address}` replay
  every settled proof as a Glicko-2 tournament (one rating period per epoch) and
  serve the leaderboard, a fixed 100-point distribution and each miner's history.
  The rating is not consensus state and has no submit route: no block field,
  transaction or API call accepts one, so a miner can only move it by settling a
  verified game (`sccp/ratings.py`, `node/service.py`). The one-period arithmetic
  is the pinned `glicko2` package (2.1.x, MIT); the replay, the epoch boundary and
  the prior stay in `sccp/ratings.py`, so a dependency bump moves a displayed
  number, never a block. A regression test covers the extreme upset (a 2200
  player losing to an 840 one) that used to drive a hand-rolled volatility search
  to a meaningless root. The explorer gains an **Elo** page (top 10 plus
  distribution) and a miner page (`#/miners/{address}`) whose SVG line chart
  plots rating per epoch; block and game rows now link a miner to that page
  instead of the bare account.
- `GET /v1/games/{game_hash}/pgn`: the move text a settlement proof carries, so
  a game page can print the PGN on a node that never cached the match's
  transcript. The moves live in the proof body inside its block, which is what
  the route reads; a node that snapshotted the block away answers 404 with a
  reason instead of an empty PGN. The explorer's game page now falls back to it,
  which is the common case for a node that only followed the chain.
- `.github/workflows/deploy-explorer.yml`: on every merge that touches `src/web`
  or `deploy/explorer`, build the bundle and publish it to
  `explorer.somecryptochessproject.com` over SSH, as a release directory behind a
  `current` symlink. The deploy never touches the chain.
- `deploy/explorer/`: the nginx origin that serves the release and proxies `/v1`
  to the node and `/relay` to the matchmaker. Same-origin paths are what make a
  hosted page work at all -- the node sends no CORS headers -- and the relay
  proxy means `#/play` needs neither a public `8646` nor `--origin`.
- `deploy/explorer/Caddyfile`: the page is served over `https`. Caddy terminates
  TLS in front of the nginx origin (now on loopback `8080`), obtains and renews
  the Let's Encrypt certificate with no external tooling, and redirects `http://`
  to `https://`. A browser address bar defaults to `https://`, and a VM with no
  listener on `443` answers that with `ERR_CONNECTION_TIMED_OUT`; `#/play` also
  signs with a key made in the page, which plain HTTP would put on the wire. The
  certificate lives in a `caddy_data` volume, so a deploy never re-issues it.
- `docs/setup/EXPLORER_DEPLOYMENT.md`: what the deploy does, the GCP firewall rules
  (`tcp:80,tcp:443`) and
  `A` record it needs, the GitHub variables (all falling back to `TESTNET_*`),
  how TLS is issued and renewed, rollback and a troubleshooting table.
- `VITE_SCCP_RELAY` may now be a path (`/relay`): `#/play` resolves it against
  the page (`relayPublicUrl`) so a relative base still prints a URL a reader can
  open. `src/web/src/lib/relay.test.ts` pins the resolution.
- `src/web/public/favicon.svg`: the explorer's tab icon, the four centre squares
  of the `#/play` board (d4, d5, e4, e5) cropped into a circle and drawn in that
  board's own `squareLight`/`squareDark` colours. `public/` is copied verbatim
  and `base: "./"` rewrites the `index.html` link to `./favicon.svg`, so one
  build serves the icon from the node's `--web` root and from a subdirectory.
- `src/web/README.md`: how to build the explorer, serve it from `sccp node run
  --web`, develop against a node with the Vite proxy, set `SCCP_NODE`,
  `VITE_SCCP_API` and `SCCP_WEB_DIST`, and what to check when a page comes up
  empty.

### Security

- Fork choice now credits chess work only to blocks that carry it. A block earns
  `(1 << seal_bits) + k * WIN_UNIT` when it carries its `k` proofs and
  `1 << seal_bits` otherwise (`chain/difficulty.py: earned_block_work`,
  `chain/block.py: connect_block`). A proofless *heartbeat* block used to earn
  the full `k * WIN_UNIT`, which made a branch of heartbeats as heavy as a
  branch of real proofs at equal height and let any miner replace history for a
  seal and a self-paid transfer.
- A proofless block must now carry **exactly one** transaction, not "at least
  one" (`chain/block.py: _check_proof_count`). The old rule was builder policy,
  so a griefing miner could fold the whole pool into one heartbeat and re-freeze
  the chain at the next epoch boundary.
- Both changes are consensus changes. `chain_work` is derived rather than
  committed, so stored blocks replay unchanged and `restore_chain` re-derives
  each weight, but nodes must agree on the credit rule: upgrade them together
  (and before the mainnet genesis freeze, since post-genesis this needs an
  activation height).
- `docs/design/THREAT_MODEL.md` and `docs/design/PROTOCOL.md` now document the heartbeat
  trade-off, the seal-only fork residual risk and the unenforced `reorg_depth`.

## [0.14.0] - 2026-11-12

A minor release: the testnet gets a face. `src/web` is a browser block explorer
and a table you can play, built with React Native for Web and Material Design,
and the node serves it itself with `sccp node run --web`.

### Added

- The explorer: an overview of the chain head, a block list paged with the node's
  `before_height` cursor (not an offset, so a reorg cannot make a page skip a
  block), a block page that prints every header field plus the coinbase,
  transactions and proofs, a games list in the node's own order, a game page with
  the match certificate and PGN, and an account page with balances, nonce, miner
  registration and the games this node lists with that seat. Routes live in the
  hash (`#/blocks/12`), so the bundle works from any static path.
- `sccp node run --web` mounts the built bundle at `/` next to the JSON API;
  `SCCP_WEB_DIST` points it at another build directory, and `VITE_SCCP_API` points
  a hosted build at a remote node.
- `#/play`: both seats are played from one tab. Two Ed25519 keypairs are generated
  in the browser, their bech32 addresses derived under the node's network id, the
  colours drawn from a room beacon with the protocol's own rule, and every move
  signed over `sccp/v1/move`; a finished game produces the canonical game hash and
  both `sccp/v1/result` signatures. The page submits no proof -- a game with no
  book opening and no opponent could not verify -- and its only request is
  `POST /v1/faucet` for the white seat.
- TypeScript ports of canonical JSON, the hash domains, bech32, Ed25519 keys, the
  match id, the colour draw, the move and result payloads and the game hash
  (`src/web/src/lib`), pinned to the Python implementation by
  `scripts/make_web_vectors.py` and `tests/unit/test_web_vectors.py`.
- `docs/guides/EXPLORE_THE_CHAIN.md`.

### Fixed

- `web_dist_root()` treats `SCCP_WEB_DIST` as an override rather than a hint: a
  directory without an `index.html` now means "no explorer" instead of silently
  falling back to a bundle elsewhere on disk.
- The `.gitignore` packaging rule `lib/` no longer swallows the explorer's
  `src/web/src/lib`, which had kept the protocol ports out of the repository.

## [0.13.0] - 2026-11-12

A minor release: `scripts/play_miner.py --on-chain` plays on **testnet**
parameters as well as devnet. The deployed chain's shape can now be rehearsed on
a laptop -- five-block epochs, one transaction per proofless block, and a proof
settled at the epoch boundary -- with no node process, no relay process and no
Docker stack, and `--games N` plays one game per epoch the way the published
stack does.

### Added

- `--network testnet` for `play_miner.py --on-chain`, which bootstraps the
  published testnet chain in process in the same `--chain-dir`, with the same
  relay, seat, clocks and proof as devnet. `sccp.devnet._bootstrap_testnet`
  replays `deploy/bootstrap_testnet_stack.py`'s schedule from
  `TESTNET_BOOTSTRAP_ACTIONS` -- funding, registration, then a commitment or
  reveal per block -- and parks the tip at height 19, the last block of epoch 3,
  with epochs 3 and 4 able to pair and epoch 5's commitments already on chain.
- Clock mining in `play_miner.py`: `_next_chain_epoch`, `_advance_chain` and
  `_mine_clock` build heartbeat blocks until an unplayed, matchable epoch opens,
  stocking the pool from `_submit_epoch_txs` when a proofless block has nothing
  to carry and the protocol still demands one transaction. A chain that drifted
  (an epoch whose reveals never landed) therefore advances instead of failing.
- `CHAIN_NETWORKS` (`devnet`, `testnet`), `TESTNET_OPPONENTS` -- the single
  opponent the published stack runs -- and `MAX_ADVANCE_BLOCKS`, so `--on-chain`
  names what it can bootstrap in process instead of failing inside `get_network`.
- `network` in the `play.json` sidecar. Resuming a chain directory on the other
  network is refused -- `chain.sqlite is a 'testnet' chain, not 'devnet'` --
  instead of opening a testnet chain with devnet parameters.

### Changed

- `play_miner.SoloTable._open_claim_window(proof)` now mines out the rest of the
  proof's epoch by height (`sccp.chain.block.epoch_end_height`) instead of
  assuming the next block settles it. On devnet that is one block and nothing
  changes; on testnet it is the four blocks that close the epoch, each carrying
  an availability commitment or a reveal, so a testnet proof lands in the block
  that opens the next epoch -- heights 20, 25, 30, one game per five blocks.
  Settlement order is co-sign, build the proof, stock the next epoch, then open
  the window, which is what lets a second game find its roster ready.
- `sccp.devnet` splits its clock into `_next_timestamp`, `_build_block`,
  `_build_and_ingest` and `_mine_heartbeat`, so the demo and the player share one
  path to a block and `_bootstrap` and `_bootstrap_testnet` differ only in the
  transactions they script. Block timestamps advance by
  `max(1, target_block_seconds)`, which keeps a five-block testnet epoch from
  drifting against a one-second devnet one.

### Fixed

- `sccp.devnet` built a block from a **new, empty** mempool whenever the caller
  left `pool` out, so a block built from the default could never carry a pending
  transaction and heartbeat mining from the node's own pool always found nothing
  to build. The default is now `service.mempool`, the pool the node validates
  against; the scripted bootstraps still pass their own pool when a block must
  carry exactly the transactions they chose.

## [0.12.0] - 2026-11-12

A minor release: the wallet reads the account it spends from out of `--node`, so
`wallet send`, `wallet balance` and `faucet send` work against a remote testnet
with nothing synced and no local chain, and every refusal names the account view
it judged. Amounts are printed in coins rather than base units, so a refused
transfer reads as the amount you typed.

### Added

- `wallet send`, `wallet balance` and `faucet send` read the spendable balance and
  the next nonce from `GET /v1/accounts/{address}` on `--node` (default
  `http://127.0.0.1:8645`). That is the node that will judge the transaction, so
  signing against its answer is the only way the two agree, and it means none of
  the three commands needs a local `chain.sqlite` or a sync. A `--node` named
  explicitly is fatal when it cannot be read; the default one is not, because
  `--data-dir` is still the fallback for building a transfer offline.
- `wallet balance --node`: the balance command accepts a node URL, so the same
  numbers a transfer would spend from are the ones it prints.
- `source` in `wallet balance --json` and `wallet send --json`: the node URL the
  account was read from, or the `chain.sqlite` path used instead.
- `WalletService.from_account_view()` builds a wallet over a single account
  exactly as a node reported it, refusing a document whose `network` or `address`
  is not the one being spent on -- which is what catches a `--node` that serves
  another chain. `WalletService.source` records where its state came from and the
  spendable-balance refusal quotes it.

### Changed

- `wallet send` and `wallet balance` print amounts in coins, not base units: a
  refused `--amount 12` now reads `has 0.00000000 spendable, the transfer needs
  12.00001000 (12.00000000 plus a 0.00001000 fee); this balance came from the
  node at http://127.0.0.1:8645` instead of the bare `1200001000`, and a fee below
  the floor says "base units" so the two units a single command mixes are not
  confused. `--bond` failures are quoted in coins too (`sccp.config.format_coins`
  is now the one formatter the CLI and the wallet share).
- When the empty balance behind a refusal or a `wallet balance` reading was read
  from a `chain.sqlite` that holds only its genesis block, both commands print a
  note on stderr: no node answered, that database knows no other balances, and
  passing the URL of the node that holds the coins as `--node` is the fix (a copy
  taken while the node runs also needs `chain.sqlite-wal`, since a copy of
  `chain.sqlite` alone opens at height 0). See
  [`docs/guides/SEND_COINS.md`](docs/guides/SEND_COINS.md), which also documents the case of two
  chains started from the same genesis, where both sides look the same to a wallet
  but only one holds the coins.

## [0.10.0] - 2026-11-12

A minor release: the testnet chain now stays self-sustaining after its bootstrap.
Blocks past the bootstrap may be heartbeat blocks, the miners commit and reveal
availability on their own, the miner paces itself so the difficulty retarget does
not outrun the roster, and a drip keeps ledger work in the pool when games draw.

### Added

- `sccp node run --mine-interval-seconds N`: the settlement miner can pace
  itself, building at most one block per `N` seconds. A block's timestamp is the
  wall clock and the difficulty retarget reads those timestamps, so a settler
  that built a block on every two-second poll made the chain look thirty times
  faster than `target_block_seconds`; at the height 30 retarget (the first one
  that is also an epoch boundary after the bootstrap) the schedule answered by
  raising `wins_required` to `2`, and a block then has to carry two wins by the
  same miner at the same height -- more than a two-miner roster wins per epoch --
  which stopped the chain. One block per target interval puts the retarget window
  in its neutral band and keeps `wins_required` at `1`. `0` keeps the old
  behaviour; the testnet stack passes `60`.
- `deploy/drip_testnet_traffic.py` and the compose `drip` service: when the node
  reports an empty transaction pool, the drip signs one ordinary faucet transfer
  and submits it through the public `POST /v1/tx`. An epoch is five blocks and a
  two-miner roster only generates four availability/reveal transactions, so an
  epoch whose games all drew ran one block short and froze at the boundary. The
  drip keeps ledger work in the pool, so the epoch crosses regardless of the
  games' results, and it holds no roster slot and needs no node internals.
- Blocks past `bootstrap_end_height` may now carry zero proofs when they carry at
  least one transaction, and such a *heartbeat* block mints no subsidy (fees
  only). A two-miner testnet froze at height 22 because every block demanded
  exactly one proof, all settled proofs are spent once, and the availability and
  reveal transactions that rebuild the roster could therefore never be mined.
  `BlockBuilder` builds the heartbeat block when the mempool has something to
  include and no proof is eligible.
- `sccp miner run --nonce-secret HEX` / `--nonce-secret-file PATH`: the miner now
  commits availability two epochs ahead and reveals it every epoch on its own, so
  the roster keeps growing after the bootstrap's one-off transactions run out.
  The old behaviour is unchanged without the secret.
- `sccp matchmaker run --node URL [--node-poll-seconds S]`: the relay follows the
  chain. `relay.json` pins one epoch, and as the chain opens later matchable
  epochs the relay swaps in their beacon and roster, so matches always reference
  an epoch whose proofs the node still accepts.
- `deploy/init_testnet_stack.py` writes `/stack/keys/miner-N.nonce` and records
  it in `stack.json`; `docker-compose.yml` passes both the secret file to the
  miners and `--node` to the relay.
- `sccp miner run --resign-after-plies N`: the miner resigns on its own turn
  once an active game reaches `N` plies, so games end decisively instead of
  drawing. Off by default; the testnet stack passes `60`, mirroring the devnet
  policy. Two engines of comparable strength draw long games, and a draw has no
  winner, so it yields no proof -- the epoch is then left with only the
  availability and reveal transactions and can stall mid-epoch.

### Changed

- A proofless *heartbeat* block now carries **exactly one** transaction instead
  of the whole pending pool. A block is also the chain's clock, so an epoch of
  `epoch_length` blocks only ends if the ledger supplies that many blocks' worth
  of work; packing every pending transaction into one block spent the same work
  while producing a single block, which froze a proofless epoch one block short
  of its boundary. `BlockBuilder` asks the mempool for one transaction
  (`select_transactions(..., limit=1)`) and the mempool validates the limit.
- Mempool proof eligibility now mirrors the consensus checklist exactly: a proof
  from epoch `e` is selectable from `epoch_end_height(e) + 1` -- the first block
  of the *next* epoch, which is where `check_proof` starts accepting it, because
  the header at `epoch_end_height(e)` still belongs to epoch `e` -- until
  `epoch_end_height(e) + claim_window` closes. `reset` and `add_proof` share the
  same `_settleable` test, so the pool is never stricter than a block (which
  would strand a proof the next block accepts, exactly the block a proofless
  epoch needs to cross its boundary) and never looser (which would offer a
  builder a proof its block cannot carry).
- A *proof* block now carries only the transactions the epoch can spare: the
  builder keeps one pending transaction per block the epoch has left and adds
  only the surplus (the epoch's last block flushes what remains, still bounded by
  `max_block_bytes`). Packing the pool into proof blocks spent an epoch's work
  without buying the epoch's blocks, so a run with four transactions and three
  proofs per epoch still stalled one block short of the boundary that would have
  made the next epoch's proofs settleable. The bootstrap window keeps the old
  behaviour and carries the whole pool, because the deploy scripts seed those
  heights offline one at a time.
- Testnet docs (README, WHITEPAPER 5.2/12.4, PROTOCOL 12.2, RUNBOOK, deploy and
  wallet guides) describe the heartbeat as one transaction per block, state that
  the reference builder's policy -- not consensus -- sets that count, and state
  the settleability window as `(epoch_end, epoch_end + claim_window]`.
- `opponent_cooldown` is now `0` on testnet (and therefore devnet), which
  disables the on-chain rematch rule there while mainnet keeps its cooldown of
  `4`. A small test roster can settle every decisive game it plays instead of
  stranding all but the first proof of an epoch; a two-miner testnet previously
  stalled after its first proof block because every later pairing was rejected
  with "played ... in epoch ...; the cooldown is 1 epochs".

### Fixed

- A miner no longer drops a win proof the node refuses because its epoch has not
  ended yet. `EngineMiner` queues the proof in `pending_proofs` and re-announces
  it on every tick (`_flush_proofs`) until the node accepts it, drops it only
  when the node reports the claim window has closed, and treats "already ..."
  refusals as settled. Announcing once lost the proof for the rest of the epoch,
  so the epoch never closed and the chain starved.
- The relay can restart over its own store. `Matchmaker.from_document` now reuses
  the sessions already stored for `open_round` (via `Matchmaker.has_round`)
  instead of opening that round again, which raised on every restart.
- The node's mempool no longer refuses proofs whose epoch has ended but whose
  claim window is still open. `add_proof` judges a proof against the block it
  would land in (`next_height`) with the same `_settleable` window the block
  checklist uses, and names that window in its error: "too early" is retryable
  and a closed claim window says so.

## [0.9.3] - 2026-11-12

A patch release: the missing-chain-database error hint now shows the command
with the global `--data-dir` option in the right position.

### Fixed

- The missing-chain-database error hint now places the global `--data-dir`
  option before `node run`, matching the CLI syntax it tells you to run.

## [0.9.2] - 2026-11-12

A patch release: the testnet deployment workflow and public documentation use
the public DNS name.

### Changed

- The testnet deploy workflow now targets the public DNS name
  (`sccp@testnet.somecryptochessproject.com`) and verifies
  `http://testnet.somecryptochessproject.com:8645/v1/status` after each deploy.
  The README and operator docs publish that endpoint instead of an IP-shaped
  example.

## [0.9.1] - 2026-11-12

A patch release: documentation and source comments now describe the shipped
protocol and testnet directly, without construction-phase labels.

### Changed

- Documentation and code comments now describe the shipped protocol and testnet
  directly instead of construction-phase labels. `docs/design/IMPLEMENTATION_PLAN.md`
  is now a forward-looking list of next steps, acceptance criteria and
  improvement areas; protocol details remain normative in `docs/design/PROTOCOL.md`.

### Fixed

- Running `pytest` through its console script (as CI does) now adds the
  repository root to `sys.path`, so `tests/unit/test_deploy_bootstrap.py` can
  import the root-level `deploy` package during collection.

## [0.9.0] - 2026-11-12

A minor release: the testnet is now deployable, fundable and operable with a
public faucet, node-side proof settlement, a deterministic two-miner bootstrap
and an automated deployment workflow.

### Added

- Public testnet faucet: `GET /v1/faucet` describes the grant and limits,
  `POST /v1/faucet` funds a recipient from the network's published faucet key,
  and `sccp faucet send` remains the operator path. Each address may receive one
  grant of up to 1000 coins per hour, and each client five grants per hour; the
  limits are in memory and reset with the node.
- Node-side proof settler: `sccp node run --mine` builds blocks around announced
  proofs, with `--miner-address`, `--no-mine-bootstrap` and
  `--mine-poll-seconds`.
- Deterministic testnet bootstrap in `deploy/bootstrap_testnet_stack.py`: it
  builds the empty bootstrap blocks through the public block API, funds and
  registers two miners, commits and reveals availability, and writes the relay
  configuration. `deploy/check_testnet_stack.py` verifies the resulting stack.
- `docker-compose.yml` now runs the node, relay, bootstrap job and two miners
  that use the real `stockfish-19` profile; `SCCP_IMAGE` selects a published
  image for CI while local runs build it.
- `.github/workflows/deploy-testnet-miners.yml`: builds and publishes the image
  to GHCR, then deploys it over SSH to the testnet VM without GCP credentials.
- Operator documentation: `docs/operations/RUNBOOK.md` (restart, faucet, mining and
  incident procedures), `docs/setup/TESTNET_DEPLOYMENT.md` (CI deployment and cost
  overview), `docs/guides/CREATE_A_TESTNET_WALLET.md` (wallet and faucet quickstart),
  `docs/setup/GCP_RESOURCE_SETUP.md` (VM, network, firewall and GitHub wiring), and an
  expanded `docs/setup/RUN_A_TESTNET_MINER.md`.
- Tests for the faucet, node miner, faucet CLI, deterministic bootstrap and
  cross-thread block persistence.

### Fixed

- A node can persist blocks written from FastAPI's sync worker threads: SQLite
  now permits cross-thread use while `NodeService.write_lock` still serialises
  every mutation.
- A block's included transactions and proofs are removed from the mempool after
  ingestion, so a settled proof cannot be mined again on the next block.

### Changed

- The compose testnet is now the funded, registered two-miner stack rather than
  three mock miners; each deploy starts from empty volumes and therefore a fresh
  chain.

### Notes

- This release completes the planned protocol and testnet scope. A block
  explorer, metrics and a 72-hour soak are follow-on operational work, tracked in
  [`docs/design/IMPLEMENTATION_PLAN.md`](docs/design/IMPLEMENTATION_PLAN.md).

## [0.8.0] - 2026-11-12

A minor release: quality verification, bonded challenges, the threat model and
operator guides for wallets, transfers and miners.

### Added

- Quality verification, bonded challenges and the threat model.
  - `sccp.protocol.challenges` now selects adjudication panels itself:
    `select_panel` ranks the bonded set by
    `H("sccp/v1/challenge", {beacon, proof_id, member})` (odd `PANEL_SIZE = 3`,
    parties excluded), `panel_verdict` aggregates a complete ballot with no
    stuffing or silence, `challenge_panel` derives the panel from the ledger, and
    `adjudicate_with_panel` resolves the challenge through `resolve_challenge`, so
    bonds and slashing settle deterministically.
  - `sccp.node.quality_sampler` turns a persistent disagreement into a challenge:
    `SamplerResult.summary` keeps the claimed summary, `.reason` is bounded by the
    protocol limit, `.evidence` is canonical JSON with the claimed and observed
    trace hashes, and `challenge_requests()` returns sorted `SamplerChallenge`
    payloads. An engine failure is still never a challenge.
  - `tests/adversarial/test_quality_attacks.py`: fabricated summaries, poisoned
    local engines, self-jury, panel divergence between nodes, weak-loser
    self-play that fails quality and is upheld on a panel vote, and stuffed or
    silent ballots; run with the new `make adversarial` target.
  - `tests/unit/test_quality.py`: scripted-engine coverage of the quality policy
    (blunder counting on each side, the reply-based fallback for moves outside
    MultiPV, decided positions, resignation bounds, the bounded LRU cache,
    strict engine-output parsing and `summary_matches`).
  - `docs/design/THREAT_MODEL.md`: assets, adversaries, attack → mitigation → residual
    risk tables, attack trees and explicit non-goals, with code references.
  - Operator guides: `docs/guides/OPEN_A_WALLET.md` (create, back up, restore and
    inspect a keyfile), `docs/guides/SEND_COINS.md` (faucet funding, transfers, fees,
    mempool settlement and troubleshooting) and `docs/setup/RUN_A_TESTNET_MINER.md`
    (relay + miner quickstart, real engines, roster edits, registration,
    availability/reveal and operational safety), linked from the README.

## [0.7.0] - 2026-11-12

A minor release: the end-to-end whitepaper, resumable on-chain demo runs and
clearer export and refusal diagnostics.

### Added

- `docs/design/WHITEPAPER.md`: a descriptive end-to-end whitepaper covering the chain,
  chess proof layer, matchmaking, mining, node/gossip, storage and operations,
  with implemented and planned behaviour kept explicit.
- `scripts/play_miner.py --on-chain`: runs now **resume** an existing
  `--chain-dir` at its next epoch instead of refusing to start; `--fresh`
  explicitly discards it. `--games N` plays several games on that one chain.
  Each proof block also carries the availability/reveal transactions the next
  game's epoch needs, and the demo chain bootstraps three funded opponents so
  consecutive proofs do not trip devnet's `opponent_cooldown`. This removes the
  old "delete `data-play` between games" step.
- The on-chain settlement now names the opponent's refusal when it will not
  co-sign, and the final report states that a non-mined game left the chain
  height unchanged and that a decisive result is required for a proof. When the
  proof is mined, the report names the winning seat and address instead of
  printing the result score next to `winner`.
- `scripts/export_block_games.py` now prints the node URL, network and tip
  before the exported block, and warns when it exports genesis because the node
  it reached serves no games. This makes the common `--network`/`--data-dir`
  mismatch (or an old node still holding port 8645) visible in the output.
- `docs/guides/PLAY_AND_EXPORT.md`: a step-by-step guide for playing a game with
  `scripts/play_miner.py --on-chain`, starting a node on the resulting chain and
  exporting the block's PGN and manifest with
  `scripts/export_block_games.py`, including resume/multi-game and wrong-node
  troubleshooting.

## [0.6.1] - 2026-11-12

A patch release: the timed relay became playable by hand, and the client can now
resign.

### Added

- `scripts/play_miner.py`: play one timed relay match by hand. Solo mode builds
  a relay, a witness key and one real `EngineMiner` in-process (devnet
  parameters, deterministic demo keys, no port, nothing on disk) and drives the
  human's seat over the same HTTP API `sccp devnet up` uses: signed joins,
  seat-signed moves, live clocks, `receipts` on demand, auto-flag and, when the
  human runs out of time, a verified `TimeoutClaim` from the opponent.
  `--relay/--key` instead takes a seat on a relay that is already serving.
  `--on-chain` builds a fresh devnet chain in `--chain-dir` (default
  `./data-play`), seats both players on it and, when the game ends, co-signs the
  result and mines the resulting `WinProof` into a block with the production
  block builder, then prints the block, proof id and a `node run` command that
  serves the chain. Draws, time forfeits and sub-20-ply games report why they
  produced no block. `tests/unit/test_play_miner.py` drives the loop headlessly
  with a fake clock and checks the on-chain settlement end to end.
- `scripts/export_block_games.py`: fetch a node's tip block (or the block given
  by `--block`, a height or hash), replay every proof PGN against its
  certificate, and write one `.pgn` per game plus a `manifest.json` with the
  block, proof and match identifiers. The export refuses a PGN that does not
  reproduce the proof's game hash, result, winner or ply count.
  `tests/unit/test_export_block_games.py` drives it through the node API.
- `RelayClient.resign` posts `POST /v1/matches/{id}/resign` and returns the
  updated `MatchView`, so a client can end its own game on the relay.

### Fixed

- `scripts/play_miner.py` hid the certified opening it started from. A session
  begins with the book line the beacon draws for the match, so the script's
  first prompt was really move 3 of a game the player had never seen: no line,
  no board, no move numbers, and black's reply — a knight that had already
  developed to f6 — read as an illegal first move. It now prints the line, the
  position it left and the move number, and numbers every reported move
  (`you played 5.Nc3`, `opponent played 5...g5`). `--seed` now derives the
  beacon too, so it changes the opening instead of replaying the same book line
  in every solo game.

## [0.6.0] - 2026-11-12

Timed relay sessions, completed: every match now runs the fixed 30+0 control on
the relay's own monotonic clock, with witness-signed receipts, automatic flags
and an opt-in round scheduler.

### Added

- The relay runs clocked sessions (`TIMED_SESSIONS` in `sccp.miner.matchmaker`).
  The second start signature activates a session and starts both clocks with the
  side to move on the clock; a `MoveRequest` may be the signed form
  `{network, match_id, seat, ply, san, clock_ms, signature}`, which is verified
  against the registered seat key before the move is applied.
- `GET /v1/matches/{id}/receipts` returns a `ClockBundle`: the time control, both
  clocks, every move receipt in ply order and the flag receipt if there is one.
  `ClockBundle.receipts` is exactly the `clock_evidence.receipts` of a
  `TimeoutClaim`, so a winner settles a flag without re-deriving the bundle.
- `MatchView` exposes `time_control`, `white_ms`, `black_ms`, `turn`, `last_ply`,
  `flagged` and a `receipts` count, and `/v1/status` reports `timed`,
  `time_control`, `round`, `round_seconds` and the relay's `witness` address.
- The relay signs its receipts when it runs with a witness key
  (`sccp matchmaker run --witness-key KEYFILE`), and auto-flags a clock that
  reaches zero even when the losing seat never answers, so a stall cannot deny
  the win.
- Opt-in round scheduler: `--round-seconds` (or `round_seconds` in the relay
  document) opens the next round on that interval up to `rounds_per_epoch`, and
  `--sweep-seconds` sets how often the serving loop sweeps clocks and rounds.
- `sccp miner run --relay-witness-key HEX` (repeatable) trusts the relay's clock
  witness. The miner pulls the relay's receipts, verifies them locally against
  those keys and builds a bonded `timeout_claim` for a flag it won;
  `MinerTick.claims` reports the match ids it settled.
- `tests/unit/test_relay_timed.py`: activation, per-mover charging, receipt
  issuance, forged-body refusal, flag-on-zero, late-move flagging, restart
  re-basing, the round schedule, the replay-independent reaper and a two-miner
  run that ends in a verified timeout claim.

### Changed

- The relay store is `format: 2`: sessions persist their clock, receipts and flag
  receipt. A live clock is re-based to "now" for the side to move on load,
  because monotonic timestamps from the previous process are meaningless.
- `MatchClock.remaining_ms` returns the stored values for a clock that has not
  started, and `MatchClock.stop(now_ms)` freezes a clock at a known instant.
- `sccp matchmaker run` starts a background service thread that sweeps the clocks
  and opens scheduled rounds; `sccp devnet up` pins the relay's millisecond clock
  so a devnet run stays deterministic.

### Fixed

- The inactivity reaper blamed a seat that had already joined: it compared seat
  *addresses* against `start_signatures`, which is keyed by colour. Only the seats
  that never joined now collect a no-show.
- `timeout_seconds` no longer abandons a live clocked session; abandoning one
  would let the losing seat escape the flag.

Quality verification, the challenge lifecycle and `sccp.node.quality_sampler`
followed in 0.8.0. The timed-session work still needed the on-chain claim
integration: the miner already built and verified the `TimeoutClaim` that the
transaction carries.

## [0.5.1] - 2026-11-12

The node, P2P, unattended miner and the rest of the CLI surface.

### Added

- `sccp node run`: serves the protocol API over uvicorn, replays the chain in
  `--data-dir`, honours `--genesis` and pull-syncs from `--peer` URLs at startup.
  A peer that is down is recorded, skipped and logged, never fatal.
  `sync_peers` in `sccp.node.service` is the library behind it.
- `sccp miner run`: the unattended loop with `--key`, `--relay`, `--node`,
  `--engine-path`, `--engine-profile`, `--nodes-per-move`, `--depth`,
  `--max-games-per-epoch`, `--poll-seconds` and `--iterations`; it reports joins,
  moves, results, proofs and refusals, and supports `--json`.
- `sccp miner register`, `sccp miner availability` and `sccp miner reveal`: sign
  registration, availability commitments and reveals against the chain in
  `--data-dir` and submit them to a node.
- `sccp wallet balance`, `sccp wallet send` and `sccp wallet history`, plus
  `sccp chain info|blocks|account|verify`: read the ledger in `--data-dir`
  (replaying it through full validation) and build transfers from it.
- `sccp faucet send`: the public testnet/devnet faucet, refused on a network
  that has none.
- `sccp devnet up --engines mock`, and `--network` on `matchmaker run`,
  `node run` and the miner commands so a global option behaves the same whether
  it is written before or after the subcommand.
- `docker-compose.yml`, `Dockerfile`, `.dockerignore` and `deploy/`: one node,
  one relay and three miners on testnet. `deploy/init_testnet_stack.py` writes
  deterministic stack keys and a relay config, and `make stack` generates and
  validates the file.
- Genesis documents are force-included in the wheel (`sccp/chain/data/genesis/`)
  and `default_genesis_path` prefers them, so `pip install sccp` followed by
  `sccp node run` works outside a source checkout.
- The OpenAPI contract is snapshotted in `tests/fixtures/openapi.json`, checked
  by `tests/unit/test_api.py` and regenerated with
  `scripts/make_openapi_fixture.py` when a change is intended.
- `tests/e2e/test_local_network.py`: two nodes on real loopback ports converge
  on the same tip after a partition, and a signed envelope crosses the wire.

### Changed

- Every top-level API response now carries the network id: `AccountView`,
  `BlockView`, `PeerView` and `DifficultyView` gained `network`, as the protocol
  API contract requires.
- The node test modules cover the delivered surface: `test_api.py`,
  `test_gossip.py`, `test_sync.py` and `test_miner_loop.py`.
- `make lint`, `make format` and CI also cover `deploy/`.

### Fixed

- `EngineMiner` no longer re-joins a pending match on every poll: it compares the
  certificate's start signatures by colour rather than by address, so a seat
  waiting for its opponent makes progress instead of collecting
  "has already joined" refusals.
- `NodeService.sync_from` records a failure for a peer it cannot reach at all, so
  `sccp node run --peer` bans a dead peer instead of silently forgetting it.

## [0.5.0] - 2026-11-12

The node, P2P gossip, the unattended engine miner and the in-process devnet.

### Added

- `sccp.node.service.NodeService`: one node's ledger, mempool, peer table,
  transcript cache and gossip dedupe, with the reads behind the API
  (`status`, `block`, `account`, `epoch`, `beacon`, `difficulty`, `game`,
  `match`, `transcript`, `mempool_view`, `transaction`, `peers_view`), the
  writes (`submit_transaction`, `announce_proof`, `add_transcript`,
  `ingest_block` with duplicate/orphan/reorg handling) and pull-sync
  (`sync_from`). `HttpPeerClient` speaks the peer API over an injected
  `httpx.Client`.
- `sccp.node.app`: the complete protocol HTTP API (status, params, blocks by
  height or hash, accounts, epochs and beacons, difficulty history, games,
  matches and transcripts, mempool, transactions, transaction and proof
  submission, the challenges placeholder, gossip and peers), with startup
  checks, a lifespan that closes storage, and one error handler per exception
  family so ledger errors become 4xx instead of 500. `sccp.node.routes` keeps
  the earlier read-only entry point working.
- `sccp.node.models`: frozen, `extra="forbid"` response models, each carrying
  the network id.
- `sccp.node.p2p`: signed gossip envelopes (`sccp/v1/gossip` domain over
  `network`, `kind`, `payload` and `sender`), content-addressed object ids,
  a bounded dedupe cache, random fanout that never echoes to the sender, a peer
  table with failure-based banning, `plan_sync`/`fetch_blocks` pull-sync, and
  `GossipKind`/`GossipError` handling that penalises peers which serve garbage
  while leaving unknown-parent blocks unpunished.
- `sccp.miner.engine_miner`: `EngineMiner`, a synchronous, clock-injected miner
  loop that joins certified matches, replays and signs moves, co-signs results,
  stops before drawing the opponent's clock down, assembles bonded timeout
  claims from verified clock evidence and only announces proofs it can rebuild
  from a transcript. It refuses matches it was not seated in, certificate
  swaps, unreproducible results and transcripts whose game hash disagrees.
- `sccp.devnet` and `sccp devnet up`: a whole network in one process. Funding,
  registration, availability and reveals are signed transactions, the relay is
  the production `Matchmaker` behind its real HTTP API, miners are
  `EngineMiner`s with deterministic mock engines, and the node mines with the
  production `BlockBuilder`. `--miners`, `--blocks`, `--genesis` and the global
  `--json` are supported; the default run mines ten blocks from four miners in
  a couple of seconds without opening a port.
- `sccp.transport.ASGITransport` and `client_for`: a synchronous ASGI transport
  for `httpx>=0.28` (whose own `ASGITransport` is async-only), so the node, the
  relay and the devnet can be exercised in-process.
- `Domain.GOSSIP` and `sccp.errors.DevnetError`.
- Unit tests for the new layers: `test_node_p2p.py`, `test_node_service.py`,
  `test_engine_miner.py`, `test_devnet.py`, plus `devnet up` CLI coverage.

### Fixed

- `EngineMiner` no longer asks the relay for a transcript before the opponent
  has co-signed the result; it returns after recording its own signature and
  finishes the match on a later poll.
- The pinned-certificate check ignores join signatures, and the pinned copy is
  refreshed after joining, so a legitimate join is not mistaken for a
  certificate swap.
- `HttpPeerClient`'s docstring no longer recommends `httpx.ASGITransport`, which
  cannot drive a synchronous client on httpx 0.28.

## [0.4.1] - 2026-11-12

### Fixed

- The publish workflow's `build and verify` job failed on release tags: its
  single test step combined `--cov=sccp` with `--cov=sccp.crypto` and
  `--cov=sccp.serialization`, and coverage.py applies `--cov-fail-under` to the
  union of measured files, so it demanded 95% whole-package coverage (89% actual)
  and the release job stopped before building the distributions. It now runs the
  project coverage gates — the whole
  package at 85%, `crypto/` and `serialization.py` at 95% — like the `ci`
  workflow does, so a release can build and publish.

## [0.3.0] - 2026-11-12

The chain, the wallet service and the block builder.

### Added

- `sccp.chain.tx`: validation and application for every transaction type in the
  plan (transfers, miner registration and bonds, witness registration, updates,
  unregistration, bond withdrawal, availability commits and reveals, bonded
  timeout claims, disputes and slash evidence), with stable `TxFailure` reasons,
  canonical `txid`, first-use public-key reveal and a coinbase constructor.
- `sccp.chain.state`: accounts, bonds, miner statistics, clock-witness registry,
  epoch records, timeout claims, `state_root`/`roster_root` and reversible
  snapshots.
- `sccp.chain.block`: headers, body merkle roots, coinbase value and maturity,
  proof rules, epoch beacon and roster roots, median-time-past timestamps, seal
  verification and `state_root` recomputation.
- `sccp.chain.chain`: block store, append, heaviest-chain fork choice, reorgs and
  orphaned transaction/proof recovery.
- `sccp.chain.mempool`: projected-state admission, one entry per
  `(sender, nonce)` and per proof id, deterministic fee-then-address ordering,
  expiry and selection under the block size cap.
- `sccp.chain.difficulty`: `wins_required`/`seal_bits` retargeting, `block_work`
  and `seal_valid`.
- `sccp.chain.storage`: SQLite persistence (WAL, schema version, block JSON, tip
  and snapshot replay) with integrity checks on load.
- `sccp.chain.timeout`: bonded `timeout_claim`/`timeout_dispute` lifecycle,
  dispute deadlines, finalisation through a `time_forfeit` proof and
  clock-witness equivocation slashing.
- `sccp.chain.genesis`: genesis documents, allocation validation (address, key
  derivation, positive amounts, duplicates), pinned-hash checks, faucet keypairs
  for test networks and `load_genesis`/`Chain.from_genesis_file`.
- `sccp.wallet.service`: balances, transfers, staking/registration helpers, fee
  estimation and on-chain history.
- `sccp.miner.block_builder`: proof and transaction selection, coinbase,
  `state_root` precomputation, sealing and build-and-append.
- `genesis/devnet.json`, refreshed `genesis/testnet.json` and
  `genesis/mainnet.json`, regenerated deterministically by
  `scripts/make_genesis.py`.
- `docs/design/PROTOCOL.md` sections 10–13: transaction envelopes and payloads,
  bonded timeout settlement, ledger state, blocks, difficulty, fork choice and
  genesis documents.

### Changed

- `Chain`, `Mempool` and block validation take the epoch's `OpeningBook`, so
  proofs are replayed against the same book the challenger used.
- `expected_interval_ms` renamed to `expected_interval_seconds`; block
  timestamps are Unix seconds.
- `MatchCertificate` carries the fixed `TimeControl`, and proofs carry clock and
  move evidence for `time_forfeit` and refused-checkmate settlements.
- `NetworkParams` gained the ledger constants: pinned `genesis_hash`,
  `mempool_ttl_blocks`, `snapshot_interval` and `reorg_depth`.

### Fixed

- Transfers debit the sender as well as crediting the recipient.
- A timeout claim's accused seat is the flagged seat, and the claim's last move
  must be the claimant's own, so a claim cannot invert the parties.

### Notes

- At this point the chain is a library: no `chain`, `miner` or `devnet` CLI
  command ships yet, and the relay does not track clocks. Both arrived with the
  node release.
- Quality challenges and proof-equivocation slashing landed in 0.8.0; this
  release rejects `challenge` transactions and `slash_evidence` payloads that
  carry `proof_id` explicitly rather than silently ignoring them.
