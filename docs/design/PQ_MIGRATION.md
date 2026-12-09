# Post-quantum signature migration (SLH-DSA third leg)

**Status:** standing plan. Not scheduled in this repo, and deliberately not a
blocker for genesis. `docs/design/THREAT_MODEL.md` §6 carries the decision (audit
PQ-01) and the price; this page is the order the work has to happen in, so the
decision can be executed without re-deriving it.

## 1. What is deployed, and what is missing

Every identity on the chain is one hybrid key, `0x01` = Ed25519 + ML-DSA-65
(`PROTOCOL.md` 10.5). That answers a quantum break of Ed25519 with a lattice
scheme, and it answers a lattice break with Ed25519 -- but it does **not** answer
a break of *both* assumptions, which is what a hash-based leg adds:
`POST_QUANTUM_REVIEW_12_9_26.md` §5 states the admission this plan exists to
retire.

The leg was deferred because there is no vetted Python implementation to build it
on: `pyca/cryptography` ships no `slhdsa` (absent in 50.0.2, absent in 51.0.1,
absent from the 52.0.0-dev1 API docs), and writing FIPS 205 in this tree is
refused by the same review at §4. A signature scheme is the one component where
"we implemented it carefully" is not an argument.

It is no longer *unscheduled*, which is worth recording accurately: upstream PRs
[#16141](https://github.com/pyca/cryptography/pull/16141) (signing) and
[#16142](https://github.com/pyca/cryptography/pull/16142) (NIST ACVP-Server
vectors) were opened by a maintainer on 2026-12-06 and add exactly the parameter
set `0x02` encodes -- `SLHDSA-SHA2128s`, 32-byte public key, 64-byte private key,
7,856-byte signature. They are open, unreviewed, un-milestoned, and still pinned
to an unreleased rust-openssl branch so the shape can be reviewed before OpenSSL
4.0 ships SLH-DSA. So the honest reading is "one or two `cryptography` releases
away, if it merges", not "years away" and not "any day".

## 2. What 0.76.0 already did, so this is a migration and not a redesign

- **`0x02` is reserved**, as
  `0x02 || ed25519(32) || mldsa65(1952) || slhdsa128s(32)`, and every 0.x release
  rejects it: a key or signature carrying `0x02` fails parsing, a keyfile whose
  `scheme` is not `ed25519-mldsa65` fails to load, and `tests/unit/test_pq.py`
  pins both. The identifier is decided, so the migration cannot drift into a
  naming argument at the worst moment.
- **No scaffolding was added.** There is no scheme dispatch table, no dual-verify
  path and no second keyfile version in the tree. A dormant code path that only
  runs "after the migration" is a surface with no test traffic; the review
  removed exactly that shape once already (the `SCHEMES`/`ADDRESS_PQ` leftovers
  pinned by `test_the_dual_scheme_plumbing_is_gone`).
- **The price is written down** in `THREAT_MODEL.md` §6: 3,374 → 11,230-byte
  signatures, ~310 → ~93 signatures per 1 MiB block, 10³–10⁴× verify cost, and the
  migration list in §4 below.
- **Per-ply data stays Ed25519** whatever happens here: moves, clock receipts and
  gossip envelopes are anchored by hybrid signatures and cannot afford 3,374
  bytes per ply (`PROTOCOL.md` 8.5, `WHITEPAPER.md` 10.5). The third leg changes
  *transactions, certificates, results and stream checkpoints*, not games.

## 3. The trigger

Any one of these starts the work:

1. a **pinned, reviewed binding** lands -- a released `cryptography` wheel whose
   `hazmat/primitives/asymmetric/slhdsa` imports and passes the NIST ACVP vectors
   (the in-flight form of this is #16141/#16142 above; do not adopt it on the day
   it ships -- one soak release, then a cross-check that its 32-byte public key
   for a given seed is byte-identical to `@noble/post-quantum/slh-dsa`, because
   genesis pins identity bytes), or a third-party binding whose review is recorded
   in this repo (2-6 weeks from someone owning it, which is why it can run in
   parallel now rather than at the freeze);
2. another implementation this tree may depend on becomes trustworthy by the same
   test (reviewed, pinned, vector-checked against NIST's known-answer tests);
3. the safety trigger in `THREAT_MODEL.md` §6 fires -- a peer-reviewed result that
   makes Module-LWE feasible at `n = 256, k = 6`.

Nothing else should. In particular, "a new release is about to go out" is not a
trigger: shipping the leg is a coordinated upgrade, not a patch.

The one ordering rule: if a released binding arrives **before the genesis freeze**,
take the leg before genesis instead of after it. Steps 2 and 3 below then fold
into the genesis definition -- one parameter edit rather than an address version,
a keyfile version, a `rules_hash` change, a dual-verify window and five lockstep
client releases. That is the same re-check `THREAT_MODEL.md` §6 records; this
paragraph exists so it is not re-derived at the freeze.


## 4. The order, and why this order

Each step names what breaks if it is taken out of turn.

1. **Measure before promising.** A throwaway benchmark -- not consensus code, not
   in the test suite -- verifying one SLH-DSA-128s signature over a 1 MiB block's
   worth of signatures, and the same block's worth of `0x01` hybrids, recorded in
   `CAPACITY.md` §4. Days of work. It converts "10³–10⁴× unmeasured" into a
   number, which is the only thing that can settle `k`, the block-size cap and the
   fee floor. It is the one step worth doing even if the migration never happens.
2. **Add the scheme, accept both.** `0x02` parses, verifies as a conjunction of
   three halves, and `0x01` still verifies. New identities are minted `0x02`;
   existing ones keep working until they rotate. This is the only step that needs
   the dependency, and the only one testable against published vectors.
3. **Move `rules_hash` once, with an activation height.** The wire shape, the
   address version and the keyfile version change in one coordinated upgrade, not
   three: `NetworkParams` gains the scheme set and the activation height, and
   blocks below it replay under `0x01`-only rules. Two upgrades would mean two
   windows in which a wallet, a node and a relay disagree about what a valid
   signature is.
4. **Address version 2.** The address hash commits the public key
   (`crypto/address.py`), so a key that gains a third leg is a *new address*, not
   an upgraded one: rotation means new addresses, moved coins and reset state.
   Step 3 is where that becomes visible to users.
5. **Keyfile version 3 and the wallet path.** The seed derivation gains a third
   domain (`sccp/v1/pq/slhdsa`), so a mnemonic still backs one account; version-2
   files load and can be upgraded explicitly, never silently. Old files must keep
   opening, because a user's coins are at the old address until they move them.
6. **Lockstep releases.** CLI, node, miner, relay, wallet, web client and bridge
   move together for step 3, because each one either parses `0x02` or rejects
   blocks that carry it. The `3_374` literal appears in 22 places across those
   clients and their vectors; the count is the checklist.

Steps 1 and 2 can start today. Steps 3-6 are one release, not four.

## 5. What must not happen

- **No half-migrated chain.** A block that mixes `0x01` and `0x02` identities is
  fine; two nodes that disagree about *which* schemes are valid at a height is a
  fork, which is why step 3 rides in `rules_hash` with an activation height.
- **No silent upgrade of an existing keyfile.** The refusal that exists today
  (`version: 2`, `scheme: ed25519-mldsa65`, typed error otherwise) stays; the
  migration adds a version, it does not relabel one.
- **No hand-rolled FIPS 205**, in consensus code or in a helper it imports.
- **No per-ply third leg.** 3,374 bytes per ply is already unaffordable; 11,230 is
  not a question worth asking (`PROTOCOL.md` 8.5).

## 6. Where the answers go

| Question | Answer lands in |
| --- | --- |
| What does one `0x02` verification cost? | `CAPACITY.md` §4 |
| Which schemes are valid, from which height? | `PROTOCOL.md` 10.5, `NetworkParams.rules_hash` |
| Which keyfile version opens which key? | `PROTOCOL.md` 10.5, `crypto/wallet.py` |
| What does a client have to change? | `PROTOCOL.md` 10.5, `docs/README.md` client pages |
| Why was this deferred, and what was the price? | `THREAT_MODEL.md` §6 (audit PQ-01) |
