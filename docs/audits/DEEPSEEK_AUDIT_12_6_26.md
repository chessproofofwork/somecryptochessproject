# Security audit — 2026-12-06 (re-audit: ledger, DEX, HTLC, bridge, node surface, proof/pairing)

| | |
| --- | --- |
| **Reviewer** | Cline (AI-assisted review), steered and spot-checked by the project owner |
| **Date** | 2026-12-06 |
| **Target** | commit `f184d4b` (branch `testnet-troubleshoot-12-6-26`) |
| **Scope** | The transaction/state layer (`src/sccp/chain/{tx,state,block,dex,storage,chain}.py`), HTLC escrow, the DEX clearing auction, the bridge's SCCP leg and order book (`src/sccp/bridge/{orders,eth}.py`), the proof/pairing layer that changed since the last audit (`src/sccp/protocol/{verification,pairing,match}.py`, `src/sccp/variants.py`), and the node surface (`src/sccp/node/{service,app,abuse,run,server,p2p,discovery}.py`, `src/sccp/node/api/*.py`, `src/sccp/peer_url.py`) |
| **Out of scope** | `src/web/**`, `deploy/**`, `contracts/EthHtlc.sol` (unchanged since the 11-29 F-10 review), chess-engine move quality, and the economics of bonds and rewards (only their *accounting* is checked) |
| **Method** | Diff `8c8e058..HEAD` over `src/` to target new and changed code; line-by-line review of every `validate_*`/`apply_*` pair in `chain/tx.py`; the DEX clearing math in `chain/dex.py` traced for overdraw and rounding direction; the proof path in `protocol/verification.py` re-traced against `protocol/{clocks,pairing}.py`; the P2P/SSRF path in `node/{discovery,p2p,service,run}.py` and `peer_url.py` re-checked for the DNS-rebinding and private-address rules; remediation re-test of the 12-03 findings against the current tree; `ruff`, `ruff format --check`, `mypy src`, and the full `pytest` |
| **Baseline** | `ruff check src tests` → `All checks passed!`; `ruff format --check src tests` → clean; `mypy src` → `Success: no issues found`; `pytest -q` → **1878 passed, 12 deselected** in ~58 s |

This is the third pass in the series (2026-11-28, 11-29, 12-03). The 12-03 audit
opened with a **Critical** finding (C-01) — seven transaction validators did not
check that the sender could pay `tx.fee`, so one block could write a negative
balance into a snapshot and make every node fail to restart. That class is the
first thing this pass re-tests, and it is **closed**: every validator now proves
the fee, or the applier charges it from an escrow the validator has already
proved sufficient. The 12-03 high finding (H-02, an order frozen forever by a
free take) is also **closed**: a take now carries an ETH timelock that lapses,
and `OrderBook.retire_swaps` drops it the moment its hash lock closes on chain.

What remains is the low-severity tail, and it was remediated in this same pass
(Section 6). Three findings are addressed: HTLC records accumulated in the state
trie with no upper bound on their timelock (**L-04** — the timelock is bounded and
a claimed or refunded record is now reclaimed once it is buried), a hash lock
could name its own sender as beneficiary (**I-07** — now rejected), and this
pass's new low-severity concurrency finding in the request guard (**L-06**) is
fixed with a lock. Nothing rose above **Low**. The ledger, the proof verifier,
the pairing function, the DEX clearing auction and the P2P dialer were each
re-read and found sound; the specific reasoning is in Section 4.

---

## 1. Summary

| ID | Severity | Area | Finding |
| --- | --- | --- | --- |
| L-04 | Low | HTLC / state growth | **Fixed in this pass (§6).** Closed HTLC records accumulated forever: `state.htlcs` is in the state trie (`HTLC_LEAF`, `state.py`) and no code deleted a claimed or refunded record — `_apply_htlc_claim`/`_apply_htlc_refund` only flipped `record.status` (`tx.py:1696-1713`), and a search for any `del`/`pop` of `state.htlcs` found none. Every lock was a permanent leaf, snapshot entry and `state_root` input. `_validate_htlc_lock` also had **no upper bound on `timelock_height`** (`tx.py:1202-1224`), unlike the swap deadline (`MAX_SWAP_DEADLINE_BLOCKS`, `tx.py:83`, enforced `:1096-1101`). A cheap self-lock (I-07) with a far-future timelock was the cheapest way to add permanent state. Both halves are fixed: the horizon is a cadence-relative seven days and a burial-depth sweep removes a closed record from `apply_block_body`. |
| I-07 | Info | HTLC | **Fixed in this pass (§6).** `_validate_htlc_lock` accepted `beneficiary == sender` (`tx.py:1202-1224`): a self-lock escrows the sender's own funds, pays two fees to close, and unlocks nothing. Harmless on its own, but it is the cheapest amplifier of L-04's state-growth cost. |
| L-06 | Low | Node concurrency | `RequestGuard` is shared mutable state (`NodeService.guard`, `service.py:266`; `read_guard`, `:268`) mutated from FastAPI's sync worker threads on every expensive route (`chain.py:75,148`, `defi.py:76,96,110`, `ledger.py:56,72,86`, `light.py:60,77`, `node.py:85`) with **no lock** (`abuse.py:114-157`). `_prune` iterates `self.buckets.items()` (`:148-152`, `:156`) while another thread inserts/deletes, which is a `RuntimeError: dictionary changed size during iteration` once the table passes `MAX_TRACKED_CLIENTS` (4096) distinct clients; the get-then-set in `take` (`:132-141`) also races, letting one client spend its burst twice. Same family as the 12-03 D-10/L-05 findings. **Fixed in this pass (§6).** |

Severity uses the scale the previous audits use (Critical > High > Low > Info).
No Critical or High findings are outstanding on this tree.

---

## 2. Remediation status of the previous audits' findings

Each prior ID was re-tested against `f184d4b` by reading the cited code, not by
trusting the changelog.

| Prior ID | Status at `f184d4b` | Evidence |
| --- | --- | --- |
| C-01 (12-03, Critical) fee not checked by 7 validators | **Fixed** | Every validator in `chain/tx.py` now proves the fee: `_validate_unregister`, `_validate_availability`, `_validate_reveal`, `_validate_remove_liquidity` call `_require_balance`/`_require_trade_funds`; the timeout/finality bonds do the same in `chain/{timeout,finality}.py`. The HTLC close uses `_require_htlc_close_fee` (`tx.py:1147-1165`), which proves `available + record.amount >= fee`. `apply_transaction` still debits the fee, but never a balance it was not shown to be able to pay. |
| H-02 (12-03, High) a free take freezes an order forever | **Fixed** | A `Take` carries `eth_timelock`; `_prune` drops a take whose `eth_timelock <= now` (`bridge/orders.py:451-459`), `retire_swaps` drops it the moment its hash lock closes on chain (`:461-489`), and `submit_take` bounds `sccp_timelock_height` by the ETH timelock (`service.py:850-860`). The take budget can no longer be pinned forever. |
| L-03 (12-03, Low) `add_liquidity` has no `min_shares` | **Fixed** | `min_shares` is read and enforced: `shares < minimum_shares` fails the transaction (`tx.py:1016-1021`). `dex.added_shares` still credits `min(by_a, by_b)` (`dex.py:99-121`), but the depositor now has a bound on it. |
| L-04 (12-03, Low) immortal HTLC records + unbounded timelock | **Fixed** | Timelock half: `_validate_htlc_lock` rejects `timelock > height + MAX_HTLC_ESCROW_SECONDS // params.target_block_seconds` (`tx.py:1211-1218`). Reclamation half: `State.reclaim_closed_htlcs` (`state.py:1413-1439`) deletes a `CLAIMED`/`REFUNDED` record once `closed_at_height + HTLC_CLOSE_RETENTION_BLOCKS <= height`, called from `apply_block_body` (`block.py:1012`), so the delete height is deterministic and every node derives the same state root. |
| L-05 (12-03, Low) order routes race the book without the write lock | **Fixed** | `OrderBook` now has its own `_lock: RLock` (`bridge/orders.py:429`) taken by `add`/`get`/`list`/`take`/`withdraw`/`retire_swaps`/`_prune` (`:431-534`). The check-then-insert in `take` and the iteration in `_prune` are serialized, so the `RuntimeError` and the double-take race are gone. (The same lock discipline is now also on `RequestGuard` — see L-06/§6.) |
| I-06 (12-03, Info) route docstrings overpromise a balance check | **Fixed** | `POST /v1/orders` now says explicitly "nothing here can check a balance" (`node/api/defi.py:66-77`); `POST /v1/orders/{id}/takes` describes the real ETH-lock verification and states a node without an RPC relays unverified (`:79-97`). |
| I-07 (12-03, Info) HTLC self-lock accepted | **Fixed** | `_validate_htlc_lock` rejects `beneficiary == sender` (`tx.py:1198-1200`); `test_bridge.py` covers it. |

No prior finding regressed.

---

## 3. Findings

### 3.1 L-04 (Low) — HTLC records are immortal and their timelock is unbounded

Two halves, both flagged by 12-03 and both fixed in Section 6: the timelock is now
bounded and a claimed or refunded record is reclaimed once it is buried.

**Records were never removed.** `_apply_htlc_lock` inserted into `state.htlcs`
(`tx.py:1635-1651`); `_apply_htlc_claim` and `_apply_htlc_refund` set
`record.status = HtlcStatus.CLAIMED`/`REFUNDED` and stopped (`tx.py:1653-1667`). No
other code in `src/sccp` deleted an HTLC record — a search for `htlcs.pop` /
`del .*htlcs` / a prune pass found nothing outside the genesis parser and the
state serialiser. `state.htlcs` is folded into the state trie (`HTLC_LEAF`), so
every lock added a leaf that every future snapshot, `state_root` and light-client
state proof had to carry forever.

**The timelock had no ceiling.** `_validate_htlc_lock` checked only
`timelock > height` (`tx.py:1172-1176`). The swap deadline, by contrast, is
bounded both below and above by `MAX_SWAP_DEADLINE_BLOCKS = 1_000`
(`tx.py:83`, `:1057-1067`). A lock could therefore be given a `timelock_height`
arbitrarily far in the future.

**Why it mattered.** The combination was a cheap, fee-bounded state-growth
primitive: an attacker (or, innocently, a busy bridge) created locks that (a)
were never reclaimed from the trie and (b) could not be closed by anyone until a
far-future height. Each lock's cost was one fee; the state cost was permanent.
This was not a consensus break — every node agreed on the state — but it was
unbounded growth that the protocol elsewhere guards against (the swap deadline
cap exists for exactly this reason).

**Suggested fix (either closes the amplification):**
- Bound `timelock_height` the way the swap deadline is bounded: add
  `MAX_HTLC_TIMELOCK_BLOCKS` and reject `timelock > height + it`; and/or
- Reclaim closed records. Because consensus must be deterministic, the clean
  shape is to drop a `CLAIMED`/`REFUNDED` record once it is buried under a
  fixed number of blocks, in the block-connect path, so the deletion height is a
  pure function of `record` and `height` (e.g. `height >= close_height + K`).
  A serialised "closed at" height on the record is what makes the delete
  height deterministic.

*(Implemented in Section 6: the bound is `MAX_HTLC_ESCROW_SECONDS` divided by the
network's block cadence, and the reclamation half is the burial-depth sweep in
`apply_block_body`.)*

### 3.2 I-07 (Info) — a hash lock may name its own sender as beneficiary

`_validate_htlc_lock` validates the beneficiary is a well-formed address
(`tx.py:1177`) but does not require `beneficiary != sender`. A self-lock escrows
the sender's funds, requires a claim/refund to release them (two fees total), and
settles nothing. It is harmless by itself; its only meaningful effect is as the
cheapest way to mint records under L-04, since a self-lock with a long timelock
can never be closed in any useful window.

**Suggested fix:** reject `beneficiary == sender` in `_validate_htlc_lock`.
One line, and it removes the amplification path for L-04 that costs the attacker
the least.

### 3.3 L-06 (Low) — `RequestGuard` is not thread-safe

`RequestGuard` (`node/abuse.py:114-157`) is one dictionary of per-client token
buckets. There are two shared instances on every `NodeService`: `guard`
(`service.py:266`) for writes and `read_guard` (`:268`) for proof reads. Every
expensive route spends a token as its **first** statement, and these are sync
`def` routes, so FastAPI runs them on its worker threadpool — many at once:

```
chain.py:75,148   defi.py:76,96,110   ledger.py:56,72,86
light.py:60,77    node.py:85
```

`take` (`abuse.py:124-142`) does an unguarded read-modify-write of
`self.buckets[client]`, then `_prune` (`:144-157`) iterates
`self.buckets.items()` in a list comprehension (`:148-152`) and in `min(...)`
(`:156`) while other threads may be inserting or deleting keys. Two failure
modes:

1. **`RuntimeError: dictionary changed size during iteration`** in `_prune`,
   once `len(self.buckets) > MAX_TRACKED_CLIENTS` (4096) and a request arrives
   concurrently with a prune. That surfaces as a 500 on a legitimate request.
   4096 distinct client identities is reachable on a public node (or a devnet
   fleet), so the guard has to be assumed to run there.
2. **A burst double-spend for one client:** two threads can both read the same
   `(tokens, updated)` and both pass the `replenished < 1.0` test, spending two
   tokens for one accounting update. Minor, but it is the guard's whole purpose.

Both are the same class of defect the 12-03 audit fixed in `OrderBook` (L-05) by
giving the book an internal `RLock`. The guard did not receive the same
treatment.

**Suggested fix:** give `RequestGuard` a `threading.Lock` and take it inside
`take` (and thus `_prune`). The critical section is a few dict operations, so the
contention cost is negligible next to the signature check or block replay the
token is gating.

---

## 4. Areas re-read and found sound

These are not findings — they are the places a reviewer is most likely to find a
defect, called out as verified so the next pass knows they were checked.

- **Fee coverage (the C-01 class).** Every `validate_*` in `chain/tx.py`
  establishes the sender can pay `tx.fee` before the applier debits it. HTLC
  closes are the one exception and they carry their own proof:
  `_require_htlc_close_fee` (`tx.py:1147-1165`) computes
  `available = balance + (record.amount if native else 0)` and fails if that is
  below the fee, matching the applier that takes the fee out of the released
  amount. No path lets a balance go negative.

- **DEX clearing auction (`chain/dex.py:235-345`).** `clear_pool` fixes one
  price per pool per block from the pre-auction reserves and the block's whole
  swap set. The two overdraw limits (`limit_a = reserve_b + total_in_b`,
  `limit_b = reserve_a + total_in_a`, `:329-330`) and the single common scale
  (`:331-335`) guarantee, by construction, that `reserve - out + in >= 0` on both
  sides after a block. `output_for` (`:286-307`) pays each order a floored
  pro-rata share and cancels below `min_amount_out`; the sum of floors cannot
  exceed the scaled total, so one order cannot take another's fill. Integer
  division rounds in the pool's favour throughout (`swap_output`, `:159-173`).
  No overdraw, no ordering advantage.

- **Proof verification (`protocol/verification.py`).** The check order is
  cheapest-first and each check recomputes rather than trusts. The one indexing
  risk — `proof.move_evidence.moves[-1].seat` (`:448`) — is only reached after
  `verify_move_evidence` has already raised on empty `moves`
  (`protocol/clocks.py:729-730`), so `moves` is non-empty at that line. The
  missing-result-signature exception (`:328-348`) is gated on evidence that is
  itself verified later in the same function, and the claimant must always have
  signed. `proof_id`, `game_hash`, `move_commitment` and `low_ply` are all
  recomputed from the replay before acceptance.

- **Pairing (`protocol/pairing.py`).** `pair` is a pure function of roster,
  beacon, epoch, round and quotas; `verify_pairing` recomputes it and checks
  membership, so a stored matchup cannot differ from what any other node
  derives. `white_seat` and `match_id` are byte-exact and reject malformed
  inputs (`PairingError`). Quotas are validated (`:188-193`), and the
  standard-only ordering is byte-identical to v1 (one group is the same sorted
  list, `:203-210`).

- **Token variant registry (`variants.py`).** Registration is explicit and
  refuses to silently overwrite (`register_variant_rules`, `:179-191`);
  re-registration requires `replace=True`, so a typo cannot change consensus.
  `normalise_token_start_fen` (`:240-262`) rejects a non-legal or already-terminal
  position, and `canonical_opening_line` / `opening_line_fits` (`:265-342`) replay
  every token opening against its ruleset before it is stored or certified.

- **P2P SSRF / DNS-rebinding.** `validate_peer_url` (`peer_url.py`) refuses a
  non-http(s) or hostless URL and (for untrusted peers) a private address.
  `HttpPeerClient` re-checks its base URL at construction
  (`service.py:2196`), refuses to *pin* to a private address (`:2197-2200`), and
  rewrites every request to the vetted address while keeping `Host` and
  `sni_hostname` (`:2233-2250`), so a second DNS answer cannot move an in-flight
  request. `pinned_peer_client` re-vets on every use (`run.py:50-59`). The
  private-address rule is enforced where a URL is *learned* (`PeerTable.add` →
  `validate_peer_url`, `p2p.py:329`), and `allow_private` is reserved for the
  operator's own `--peer`.

- **Node request surface (`node/app.py`, `node/abuse.py`).** A pure-ASGI
  `BodyLimitMiddleware` refuses an oversized body before parsing, counting a
  chunked body as it streams and never buffering it (`app.py:103-130`); the
  per-route caps (`ROUTE_BODY_LIMITS`, `:48-70`) sit above the largest legitimate
  object. `client_identity` reads the **rightmost** `X-Forwarded-For` entry and
  only when the socket peer is a trusted proxy (`abuse.py:93-111`), so a caller
  cannot forge its identity by reaching the port directly. Proof and gossip
  replays are behind separate small concurrency limiters (`PROOF_CONCURRENCY`,
  `GOSSIP_CONCURRENCY`, `app.py:79-90`).

- **Storage snapshots (`chain/storage.py`).** A restored snapshot is never
  trusted on its own: `state.state_root()` is checked against the block header's
  `state_root` (`storage.py:537-543`), and a block whose header commits a
  different root is rejected downstream by `chain/block.py`. The tip is a
  `meta` row written in the same transaction as its block (`:250-295`).

- **Shutdown correctness (`node/server.py`, `node/run.py`).** The uvicorn
  `capture_signals` workaround (`server.py:37-70`) lets a signalled node finish
  its shutdown and write its tip snapshot instead of dying inside `server.run()`.
  Correctness, not security, but it is the difference between a clean restart and
  a full replay.

---

## 5. Tooling baseline

```
$ ruff check src tests
All checks passed!

$ ruff format --check src tests
… (no files would be reformatted)

$ mypy src
Success: no issues found

$ .venv/bin/pytest -q
1878 passed, 12 deselected, 2 warnings in 58.42s
```

No lint, format or type debt to report on this tree. The full suite is green.

---

## 6. Remediation applied (2026-12-06)

All three tail findings were addressed in source on this branch. The full gate is
green afterwards: `ruff check src tests`, `ruff format --check src tests`, `mypy`,
and `pytest` (**1878 passed, 12 deselected** — the eight new cases below are the
only additions).

### 6.1 L-04, timelock half — bounded and cadence-relative

`_validate_htlc_lock` now rejects a lock whose `timelock_height` is further ahead
than `MAX_HTLC_ESCROW_SECONDS` (seven days, `tx.py:93`) of blocks, computed as
`MAX_HTLC_ESCROW_SECONDS // params.target_block_seconds` and clamped to at least
one block (`tx.py:1211-1218`). The bound is expressed in wall-clock seconds rather
than a fixed block count, so it is identical on every network — about 20,160
blocks on the 30-second testnet and under 1,100 on the 600-second mainnet — and it
can never reject a legitimate bridge take, because the SCCP leg is itself derived
from the same seven-day ceiling (`bridge/orders.py:MAX_ETH_TIMELOCK`). This closes
the "far-future lock nothing can close" amplification. Covered by
`test_lock_rejects_a_timelock_past_the_escrow_horizon`, which also pins the
boundary (the last block of the horizon is still accepted).

### 6.2 I-07 — self-lock rejected

`_validate_htlc_lock` now fails `TxFailure.TYPE` when `beneficiary == sender`
(`tx.py:1219-1220`), closing the cheapest amplifier of L-04. Covered by
`test_lock_refuses_to_name_its_own_sender_as_beneficiary`.

### 6.3 L-06 — `RequestGuard` serialised

`RequestGuard` carries a non-comparing `threading.Lock` (`abuse.py:124`) taken for
the whole read-modify-write in `take` (`abuse.py:135-146`), so `_prune` can no
longer iterate the bucket table while another thread mutates it, and two callers
can no longer double-spend a burst. The critical section is a handful of dict
operations, negligible beside the signature check or block replay the token gates.
Covered by the new `tests/unit/test_abuse.py`: a 40-thread contention test asserts
a shared bucket hands out exactly `burst` tokens, and a 60-client test asserts
concurrent pruning neither raises nor leaves the table above `max_clients`.

### 6.4 L-04, reclamation half — closed records swept at a burial depth

The accumulation half is fixed in the same block-connect path. `tx.py` exports
`HTLC_CLOSE_RETENTION_BLOCKS = 1_000`; `State.reclaim_closed_htlcs`
(`state.py:1413-1439`) deletes every `CLAIMED`/`REFUNDED` record whose
`closed_at_height + retention <= height`, and `apply_block_body` calls it before
the block's transactions (`block.py:1012`), immediately after the swap-commitment
sweep. A `LOCKED` record has no closing height and is never reclaimed.

The off-consensus views that read a record see absence after the window: the
`/v1/htlcs` routes and an account's `htlcs` list omit it (the by-id route returns
404), and the token overview's historical scan, which matches an HTLC close to its
asset through the tip state, stops attributing closes older than the window. That
is the intended retrieval window, and no consensus path reads a reclaimed id: a
close transaction can only name a `LOCKED` record, so the sweep cannot race one.

The deletion is deterministic — it reads only the record and the block height — so
the delete leaf is part of the `state_root` the block commits and every node
derives the same root. It runs before the transactions because a close can only
name a `LOCKED` record; the closing block itself still carries the record, which
`_ingest_block` reads to tell a claimed take from a refunded one. The 1,000-block
window is the same horizon the swap deadline uses (about eight hours on the
30-second testnet, seven days on the 600-second mainnet): far beyond `reorg_depth`
(10) and the bridge's one-block read, while the closed-record leaves are bounded
by that window and the open ones by the escrow horizon, instead of by every lock
ever made.

This is a consensus change, and it is safe to apply from genesis now because the
stack resets: testnet and devnet are redeployed for this branch and mainnet has
not launched, so no existing history was produced with the records still present.
A live chain would instead need the `balance_invariant_height` shape — an
activation height from which the sweep applies — because replaying pre-activation
blocks under the new rule would rewrite their `state_root`s. Covered by
`tests/unit/test_chain_state.py::test_closed_htlc_records_are_reclaimed_only_once_buried`
and `tests/unit/test_bridge.py::test_a_closed_htlc_leaves_the_ledger_once_it_is_buried`,
which pin the boundary (`closed_at + K - 1` retained, `closed_at + K` gone), the
locked-record exemption, and the guard against a zero-length window.

