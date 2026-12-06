# Security audit — 2026-12-06 (re-audit: ledger, DEX, HTLC, bridge, node surface, proof/pairing)

| | |
| --- | --- |
| **Reviewer** | Cline (AI-assisted review), steered and spot-checked by the project owner |
| **Date** | 2026-12-06 |
| **Target** | commit `f184d4b` (branch `testnet-troubleshoot-12-6-26`) |
| **Scope** | The transaction/state layer (`src/sccp/chain/{tx,state,block,dex,storage,chain}.py`), HTLC escrow, the DEX clearing auction, the bridge's SCCP leg and order book (`src/sccp/bridge/{orders,eth}.py`), the proof/pairing layer that changed since the last audit (`src/sccp/protocol/{verification,pairing,match}.py`, `src/sccp/variants.py`), and the node surface (`src/sccp/node/{service,app,abuse,run,server,p2p,discovery}.py`, `src/sccp/node/api/*.py`, `src/sccp/peer_url.py`) |
| **Out of scope** | `src/web/**`, `deploy/**`, `contracts/EthHtlc.sol` (unchanged since the 11-29 F-10 review), chess-engine move quality, and the economics of bonds and rewards (only their *accounting* is checked) |
| **Method** | Diff `8c8e058..HEAD` over `src/` to target new and changed code; line-by-line review of every `validate_*`/`apply_*` pair in `chain/tx.py`; the DEX clearing math in `chain/dex.py` traced for overdraw and rounding direction; the proof path in `protocol/verification.py` re-traced against `protocol/{clocks,pairing}.py`; the P2P/SSRF path in `node/{discovery,p2p,service,run}.py` and `peer_url.py` re-checked for the DNS-rebinding and private-address rules; remediation re-test of the 12-03 findings against the current tree; `ruff`, `ruff format --check`, `mypy src`, and the full `pytest` |
| **Baseline** | `ruff check src tests` → `All checks passed!`; `ruff format --check src tests` → clean; `mypy src` → `Success: no issues found`; `pytest -q` → **1870 passed, 12 deselected** in ~63 s |

This is the third pass in the series (2026-11-28, 11-29, 12-03). The 12-03 audit
opened with a **Critical** finding (C-01) — seven transaction validators did not
check that the sender could pay `tx.fee`, so one block could write a negative
balance into a snapshot and make every node fail to restart. That class is the
first thing this pass re-tests, and it is **closed**: every validator now proves
the fee, or the applier charges it from an escrow the validator has already
proved sufficient. The 12-03 high finding (H-02, an order frozen forever by a
free take) is also **closed**: a take now carries an ETH timelock that lapses,
and `OrderBook.retire_swaps` drops it the moment its hash lock closes on chain.

What remains is the low-severity tail. Two findings from 12-03 are still open —
HTLC records accumulate in the state trie with no upper bound on their timelock
(**L-04**), and a hash lock may name its own sender as beneficiary (**I-07**) —
and this pass adds one new low-severity concurrency finding in the request
guard (**L-06**). Nothing in this pass rises above **Low**. The ledger, the
proof verifier, the pairing function, the DEX clearing auction and the P2P
dialer were each re-read and found sound; the specific reasoning is in Section 4.

---

## 1. Summary

| ID | Severity | Area | Finding |
| --- | --- | --- | --- |
| L-04 | Low | HTLC / state growth | **Still open from 12-03.** Closed HTLC records are never removed: `state.htlcs` is in the state trie (`HTLC_LEAF`, `state.py`) and no code deletes a claimed or refunded record — `_apply_htlc_claim`/`_apply_htlc_refund` only flip `record.status` (`tx.py:1653-1667`), and a search for any `del`/`pop` of `state.htlcs` finds none. Every lock is a permanent leaf, snapshot entry and `state_root` input. `_validate_htlc_lock` also has **no upper bound on `timelock_height`** (`tx.py:1168-1180`), unlike the swap deadline (`MAX_SWAP_DEADLINE_BLOCKS`, `tx.py:83`, enforced `:1057-1067`). A cheap self-lock (I-07) with a far-future timelock is the cheapest way to add permanent state. |
| I-07 | Info | HTLC | **Still open from 12-03.** `_validate_htlc_lock` accepts `beneficiary == sender` (`tx.py:1168-1180`): a self-lock escrows the sender's own funds, pays two fees to close, and unlocks nothing. Harmless on its own, but it is the cheapest amplifier of L-04's permanent-state cost. |
| L-06 | Low | Node concurrency | `RequestGuard` is shared mutable state (`NodeService.guard`, `service.py:266`; `read_guard`, `:268`) mutated from FastAPI's sync worker threads on every expensive route (`chain.py:75,148`, `defi.py:76,96,110`, `ledger.py:56,72,86`, `light.py:60,77`, `node.py:85`) with **no lock** (`abuse.py:114-157`). `_prune` iterates `self.buckets.items()` (`:148-152`, `:156`) while another thread inserts/deletes, which is a `RuntimeError: dictionary changed size during iteration` once the table passes `MAX_TRACKED_CLIENTS` (4096) distinct clients; the get-then-set in `take` (`:132-141`) also races, letting one client spend its burst twice. Same family as the 12-03 D-10/L-05 findings. |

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
| L-04 (12-03, Low) immortal HTLC records + unbounded timelock | **Open** | See Section 3.1. No deletion path in `tx.py`/`state.py`; no `MAX` on `_validate_htlc_lock`'s `timelock_height`. |
| L-05 (12-03, Low) order routes race the book without the write lock | **Fixed** | `OrderBook` now has its own `_lock: RLock` (`bridge/orders.py:429`) taken by `add`/`get`/`list`/`take`/`withdraw`/`retire_swaps`/`_prune` (`:431-534`). The check-then-insert in `take` and the iteration in `_prune` are serialized, so the `RuntimeError` and the double-take race are gone. (The same lock discipline was *not* applied to `RequestGuard` — that is L-06.) |
| I-06 (12-03, Info) route docstrings overpromise a balance check | **Fixed** | `POST /v1/orders` now says explicitly "nothing here can check a balance" (`node/api/defi.py:66-77`); `POST /v1/orders/{id}/takes` describes the real ETH-lock verification and states a node without an RPC relays unverified (`:79-97`). |
| I-07 (12-03, Info) HTLC self-lock accepted | **Open** | See Section 3.2. |

No prior finding regressed.

---

## 3. Findings

### 3.1 L-04 (Low) — HTLC records are immortal and their timelock is unbounded

Two halves, both unchanged from 12-03.

**Records are never removed.** `_apply_htlc_lock` inserts into `state.htlcs`
(`tx.py:1635-1651`); `_apply_htlc_claim` and `_apply_htlc_refund` set
`record.status = HtlcStatus.CLAIMED`/`REFUNDED` and stop (`tx.py:1653-1667`). No
other code in `src/sccp` deletes an HTLC record — a search for `htlcs.pop` /
`del .*htlcs` / a prune pass finds nothing outside the genesis parser and the
state serialiser. `state.htlcs` is folded into the state trie (`HTLC_LEAF`), so
every lock adds a leaf that every future snapshot, `state_root` and light-client
state proof must carry forever.

**The timelock has no ceiling.** `_validate_htlc_lock` checks only
`timelock > height` (`tx.py:1172-1176`). The swap deadline, by contrast, is
bounded both below and above by `MAX_SWAP_DEADLINE_BLOCKS = 1_000`
(`tx.py:83`, `:1057-1067`). A lock can therefore be given a `timelock_height`
arbitrarily far in the future.

**Why it matters.** The combination is a cheap, fee-bounded state-growth
primitive: an attacker (or, innocently, a busy bridge) creates locks that (a)
are never reclaimed from the trie and (b) cannot be closed by anyone until a
far-future height. Each lock's cost is one fee; the state cost is permanent.
This is not a consensus break — every node agrees on the state — but it is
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

### 3.2 I-07 (Info) — a hash lock may name its own sender as beneficiary

`_validate_htlc_lock` validates the beneficiary is a well-formed address
(`tx.py:1177`) but does not require `beneficiary != sender`. A self-lock escrows
the sender's funds, requires a claim/refund to release them (two fees total), and
settles nothing. It is harmless by itself; its only meaningful effect is as the
cheapest way to mint permanent records under L-04, since a self-lock with a
far-future timelock can never be closed in any useful window.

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
1870 passed, 12 deselected, 2 warnings in 62.80s
```

No lint, format or type debt to report on this tree. The full suite is green.

---

## 6. Recommendations, in priority order

1. **L-04 — bound the HTLC timelock and reclaim closed records.** Add
   `MAX_HTLC_TIMELOCK_BLOCKS` to `_validate_htlc_lock` mirroring the swap
   deadline (`tx.py:1172-1176`), and add a deterministic close-burial delete in
   the block-connect path so a `CLAIMED`/`REFUNDED` record leaves the trie after
   a fixed depth. The timelock bound alone stops the far-future case; the delete
   stops the accumulation that a busy bridge produces honestly.
2. **I-07 — reject `beneficiary == sender`** in `_validate_htlc_lock`
   (`tx.py:1177`). One line; removes the cheapest amplifier of L-04.
3. **L-06 — give `RequestGuard` a lock** taken inside `take`
   (`abuse.py:124-142`). It is the same fix the 12-03 audit applied to
   `OrderBook` (L-05); the critical section is a few dict operations.

None of these is urgent enough to gate a release on its own; together they close
the remaining low tail and the state-growth primitive that the last two audits
have both flagged.

