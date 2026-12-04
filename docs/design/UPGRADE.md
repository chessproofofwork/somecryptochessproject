# Upgrades: signalling, activation and rollback

> Status: process, not wire format. The consensus rules an upgrade changes are
> normative in [`PROTOCOL.md`](PROTOCOL.md); this page is how a change is rolled
> out without a split, and what is *not* safe to attempt.

## 1. What the chain already commits to

| Committed value | Where | What a mismatch does |
| --- | --- | --- |
| `header.version` | every block header (`HEADER_VERSION`, currently `1`) | a node refuses any other value (`BlockFailure.SCHEMA`); it is the switch that makes a hard fork visible instead of silent |
| genesis document `version` | `genesis/*.json`, `GENESIS_DOCUMENT_VERSION` | the genesis hash changes, so `NetworkParams.genesis_hash` must move with it and a node refuses to start on a chain it does not pin |
| `rules_hash` | the **genesis** header (`BlockHeader.rules_hash`), inherited by every block through `prev_hash` | a digest of every consensus-relevant `NetworkParams` field, activation heights included. A node whose parameters derive a different digest rejects the genesis (`ChainError`) before connecting anything, and `sync_from` refuses a peer that publishes a different one in `/v1/status` |
| `NetworkParams` | `src/sccp/config.py`, frozen | every consensus constant is in one immutable object, and `rules_hash` is what a block commits to |

The activation height is not a free-standing declaration: it is one of the fields
`rules_hash` covers, so "which rules was this block built under" is answerable
from the genesis header — and only from there. Two nodes that agree on the
genesis hash necessarily agree on every rule-set field; a node whose parameters
differ is on a different chain from height 0, which is what `Chain` reports.
`header.version` is the wire *format* version (`HEADER_VERSION`), not the rule-set
signal; it changes only when the header's encoding changes.

`/v1/status` publishes both `protocol_version` and `rules_hash`, and `sync_from`
compares both before planning a pull: a peer on another rule set, or speaking
another protocol, is refused instead of being learnt from block by block.

## 2. The upgrade procedure

1. **Land the change behind a documented rule.** Consensus changes ship with the
   `PROTOCOL.md` text, the parameters they touch, and a test that shows both the
   old and the new behaviour. No silent rule changes: if a field is removed, the
   payload that still carries it must fail (§3).
2. **Rehearse on devnet, then testnet.** Devnet is deterministic and fixtures pin
   their hashes; testnet resets on deploy. A change that only works on a reset
   chain is not ready for mainnet, which cannot reset.
3. **Bump `HEADER_VERSION` when the *encoding* changes.** A removed payload key, a
   new required header field, a different hash preimage: all of these are version
   bumps, because old nodes recompute a different hash for the same block. A
   change to a *rule* (a constant, an activation height) is not: it changes
   `rules_hash`, and therefore the genesis hash, which is a stronger and earlier
   signal than a version number.
4. **Fix the rule set before genesis, or accept a reset.** A change to a
   consensus field changes `rules_hash` and therefore the genesis hash, so it is
   a *new chain*: devnet and testnet reset, mainnet cannot. The `*_height` fields
   exist for a chain that is launched with a rule scheduled to start later (and
   for replaying a history that was validated before it); they cannot be edited
   into a running chain, and that is the point -- the rule set a block was built
   under is answerable from height 0, not from an operator's configuration.
5. **Move the pinned hashes in the same commit.** `genesis_hash`,
   `tests/fixtures/openapi.json`, the web types and the genesis documents are
   part of the change, never a follow-up: a release that disagrees with its own
   fixtures cannot be verified by anyone else.

## 3. Removing a field: the pattern this repository uses

`max_games_per_block` is the worked example. It was declared, validated, stored
and served, and no consensus check read it. Removal was:

* delete the field from the parameter model, so no new value can exist;
* delete it from the transaction payload's allowed set, so an old client's
  transaction is a **schema error** rather than a silently ignored key;
* regenerate the genesis documents, the pinned `genesis_hash` values and the
  API fixture in the same change;
* say so in `PROTOCOL.md` -- an old payload fails, and why.

The alternative -- accept and ignore -- is what makes wire formats rot: a field
that reads like a promise and does nothing.

## 4. Rollback

Rollback is only safe **before** the activation height a chain was launched with.
After it, the new blocks are invalid to the old rules, so downgrading a single
node makes it stop following the chain; downgrading the network means discarding
every block after the activation height, which is a coordinated reset of that
chain and is only acceptable on a chain that resets anyway (testnet, devnet).

Because `rules_hash` is committed at genesis, a rule-set change that was not in
the genesis is not an upgrade at all: it is a proposed new chain, and every node
that pins the old genesis refuses to follow it (`ChainError` at height 0, or a
`GossipError` from `sync_from`). That is deliberate -- the alternative is the
silent divergence this page exists to prevent -- and it means the rule set has to
be right before a network is announced, not patched afterwards.

The procedure is therefore:

1. **Before activation:** stop the rollout, revert the release, keep the chain.
   Nothing was invalid under the old rules, so every node simply resumes.
2. **After activation, testnet/devnet:** redeploy and reset. The stack is
   deterministic from genesis, so a reset is cheap.
3. **After activation, mainnet:** there is no rollback. The mitigation is
   forward: ship a corrective release under the same rule set (an encoding change
   is a `header.version` bump), keep the old nodes running so the chain stays live
   under whichever rules the majority of *work* follows, and document the
   incident. This is why step 2 of §2 exists.

## 5. What an operator checks after an upgrade

* `sccp node status` reports the same `genesis_hash` and a height that advances.
* `sccp verify proof` on a recent game passes, including its beacon.
* The explorer shows blocks after the activation height with the new fields.
* For a drand network: `GET /v1/drand/{round}` answers for the round the tip's
  boundary needs (`PROTOCOL.md` 6), or the boundary will stall.
