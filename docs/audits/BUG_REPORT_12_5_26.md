# Bug report — 2026-12-05 (the pool prices a swap the chain does not, a first depositor can price everyone else out, and an eviction that runs before the checks)

| | |
| --- | --- |
| **Reviewer** | Cline (AI-assisted review), steered and spot-checked by the project owner |
| **Date** | 2026-12-05 |
| **Target** | commit `76fa2d2` (branch `audit-12-5-26`), `sccp 0.63.1` |
| **Scope** | The mempool's admission and eviction path (`src/sccp/chain/mempool.py`), the state it projects (`chain/tx.py: _apply_swap`, `apply_transaction`), the block builder that consumes it (`src/sccp/miner/block_builder.py`, `src/sccp/node/miner.py`), the clearing auction it has to agree with (`chain/dex.py: clear_pool`, `chain/tx.py: plan_swaps`, `chain/block.py: apply_block_body`), and the DEX deposit path (`chain/dex.py: initial_shares`, `added_shares`, `chain/tx.py: _validate_add_liquidity`, `_apply_add_liquidity`). **Added to the scope of this pass at the owner's request, and recorded in Section 10:** the proof paths (`protocol/verification.py`, `light/proofs.py`), finality (`chain/finality.py`), the HTLC bridge (`chain/tx.py`'s HTLC transactions, `bridge/{config,orders,eth,evm}.py`), the wallet KDF path (`crypto/wallet.py`), and the node's request and gossip limits (`node/abuse.py`, `node/app.py`, `node/p2p.py`) |
| **Out of scope** | The chess engine (`src/sccp/chess/`), the economics of bonds and rewards, the browser wallet UI, and `contracts/EthHtlc.sol` as a contract — the bridge is read from this repository's side of it only. Proofs, finality, the HTLC bridge, the wallet KDF path and the rate limits were **out** of the first draft and are in scope now: Section 10 records, per surface, what was read and why it produced no finding. |
| **Method** | Every reader and writer of the mempool projection traced to its call site; four runnable repros (Appendix A) driven against the shipped code and the repository's `.venv`, each one an assertion about behaviour rather than an eyeball; a read of `PROTOCOL.md` 10.1, 10.7 and 12 against what the code does; baseline `ruff`, `mypy` and the full suite (Section 8). Nothing in this report changes a source file: the repros were deleted before the baseline was taken. The five surfaces added in the second pass (Section 10) were read for the shape the three defects share — a boundary one component checks and another relies on — and Section 10 names, per surface, the guard, the state transition behind it and the test that pins both, so the reading can be checked rather than repeated. |
| **Baseline** | `ruff check src tests` clean, `ruff format --check src tests` clean (234 files), `mypy src` clean (108 files), `pytest` green: 1860 passed, 12 deselected, 2 warnings in 58 s (Section 8) |
| **Fix status** | All five findings are fixed in `0.64.0`; Section 11 records, per finding, the files changed, the test that pins it and what the fix deliberately leaves alone. The fixed tree runs `ruff`, `ruff format --check` and `mypy src` clean, and `pytest`: 1867 passed, 12 deselected |

The mempool is allowed to be wrong about *policy* — it is this node's opinion about
what to hold — but it is not allowed to be wrong about *pricing*, because the
builder reads the pool's own projection as a promise that a body will apply. Three
places where that promise is broken, in descending order of what it costs:

**H-01** is a first-depositor attack on the DEX that steals most of the next
depositor's deposit. It needs one pool creation, two deposits and one withdrawal,
and it makes the victim's deposit *unrepresentable in shares* rather than merely
badly priced: the deposit lands, the shares do not.

**H-02** is the projection/auction split. `Mempool.add_transaction` and
`Mempool.select_transactions` fill a swap at the **marginal** price against the
pool's running reserves (`chain/tx.py:1464-1473`, `chain/mempool.py:265`, `:458`),
while `apply_block_body` fixes one clearing price for the block before applying
anything (`chain/block.py:1014-1017`). Two swaps in one body therefore settle at
two different prices, and a transaction that spends the proceeds of the pool's own
projection makes the selected body invalid. `BlockBuilder.build` calls
`apply_block_body` on its own body (`miner/block_builder.py:276-278`) and lets the
`BlockValidationError` out, and `Miner.mine_once` catches it as an `SccpError`,
logs it and returns `None` (`node/miner.py:161-185`). The pool is not touched, so
the next poll fails the same way: every node that gossiped those transactions
stops producing blocks, and the height they are stuck at is the one that would
have expired them.

**M-03** is the eviction order in `add_transaction`: `_evict_for` runs *before*
`validate_transaction` (`chain/mempool.py:248-262`), so a transaction that is then
rejected has already deleted other senders' queues. The rejected transaction is
never admitted, so it is never charged, never mined and never nonce-limited — one
keypair, no balance, unlimited attempts, and the honest work is gone.

**L-04** is the documentation of that same promise: `PROTOCOL.md` 10.1 and 10.7
describe an auction only the validator applies and a validation order the pool does
not keep.

---

## 1. Summary

| ID | Severity | Area | Finding |
| --- | --- | --- | --- |
| H-01 | **High** | DEX / user funds | A pool's first depositor can skew the share price so that the next deposit mints a single share against an arbitrary amount. `initial_shares` is `isqrt(a * b)` with no floor (`chain/dex.py:56-60`), `_validate_create_pool` accepts the smallest pair that mints anything at all (`chain/tx.py:977-986`; `1` and `1` pass), and `_apply_add_liquidity` takes **both** amounts while minting `min(by_a, by_b)` shares (`chain/tx.py:1426-1438`, `chain/dex.py:63-83`). Measured: the attacker deposits `1e9 + 1` into a fresh pool, the victim deposits `1e9 + 1e9`, the attacker withdraws 2 of 3 shares and nets **+333,333,333 native, +666,666,666 token**; the victim's `10` ZQWX becomes `6.67` ZQWX and `3.33` C960 and they hold 1 share of 3 for good. A deposit that *is* proportional to the skewed reserves is diluted just the same (1 share of 3), and a smaller one is refused outright, so no wallet-side ratio fixes it. |
| H-02 | **High** | Mempool / liveness | The pool prices swaps at the marginal, sequential price (`chain/mempool.py:265`, `:446-458` against `_apply_swap`'s no-auction branch, `chain/tx.py:1504-1511`); the block prices them at one clearing price from the block's start-of-block reserves (`chain/block.py:1014-1017`). A sender's round trip through one pool therefore projects more than the block pays (`100,008,685,582` against `99,990,659,089` in the repro, an 18,026,493-unit shortfall at 10/20 ZQWX reserves), and a follow-up transaction that spends the projected balance is **admitted by the pool, selected by `select_transactions`, and refused by `apply_block_body`**. `BlockBuilder.build` raises instead of re-selecting; `Miner.mine_once` catches the error, records the text on `self.last_error`, tries the next candidate miner address — each rebuilds the same body from the same pool and fails identically — and returns `None` with the pool untouched, so every later poll repeats the cycle. The chain cannot advance until an operator clears the pool or a block arrives from somewhere else — and no block can, while every node is stuck on the same body. One account and about 11 ZQWX are enough. |
| M-03 | Medium | Mempool / admission | `add_transaction` calls `_evict_for` (`chain/mempool.py:250`) before `validate_transaction` (`:252-262`), and eviction has no undo: a transaction rejected for balance, signature, nonce or any type rule has already dropped the cheapest-per-byte sender's whole queue (measured: 1 pending tx becomes 0, `honest victim still pending? False`, and the victim is neither mineable nor re-added). The rejected transaction is never inserted, so it pays nothing, does not consume its nonce and needs no funds: a fresh keypair and a 128 KiB payload (`max_tx_bytes`, `config.py:750`) evicts 128 KiB of honest work per request, and ~128 such requests empty a 16 MiB pool (`DEFAULT_MAX_BYTES`, `chain/mempool.py:28`) for nothing. Because eviction precedes the signature check, the payload need not even be signed. |
| L-04 | Low | Documentation | `PROTOCOL.md:914-919` says the validation order is "identical in both places" and that "blocks rerun the whole checklist from scratch, so a mempool bug cannot make an invalid block valid"; `PROTOCOL.md:1246-1249` says the auction is what "a node applies" and "the block validator computes it before applying any transaction". Both sentences are true as written and both are read as guarantees they are not: the pool's admission path runs `_evict_for` before the checklist (M-03), and the *builder*, not only the validator, is what has to price the auction (H-02). `PROTOCOL.md:1257-1261` then tells a client that wants certainty to "re-sign with a wider `min_amount_out`" — advice it cannot act on, because the pool reports the cancelled order as filled. |
| I-05 | Info | Mempool / policy | `_evict_for` ranks senders by fee per canonical byte (`chain/mempool.py:182`) to "keep what a builder would pick first". Every ordinary transaction pays `min_fee` (`config.py:724`), so the ranking degenerates to `1 / size`: the **largest** pending transactions — a pool creation, a multi-asset transfer, a registration — are evicted first, and a 128 KiB attacker transaction outranks every honest one. The stated intent and the arithmetic disagree whenever fees are flat. |

Severity uses the scale the previous audits use: **High** is "fix before mainnet
genesis, or the chain is wrong"; **Medium** is "a party can be made to misbehave
or to waste resources without breaking consensus"; **Low** is "a real defect
with a narrow trigger"; **Info** is an observation or a documentation mismatch.

H-01 and H-02 are High for the two different reasons that scale names. H-01 is
the chain being wrong about who owns what: no node disagrees, every node applies
the same theft, and the victim's wallet has nothing to check it against. H-02 is
the chain stopping: nothing is stolen and no state is corrupted, but a network
whose every builder refuses to build the next height is not a network, and the
recovery is an operator command, not a timeout.

Section 10 sits outside that argument on purpose. It records the five surfaces the
first draft excluded and this pass added — proofs, finality, the HTLC bridge, the
wallet KDF path and the node's rate limits — each read for the same shape the
defects below have, and each clean. That is a narrower claim than "safe" and a
wider one than silence: it is the difference between a reader who knows we looked
and a reader who assumes we did not.

---

## 2. H-01 (High) — the first depositor sets the share price, and the second deposit mints one share

A pool is minted at `isqrt(a * b)` shares no matter how small `a` and `b` are, and
every later deposit mints `min(by_a, by_b)` shares computed from the reserves that
exist when the deposit lands. Both facts are individually reasonable. Together
they let whoever creates the pool choose the price of every share after it, and
`_apply_add_liquidity` keeps the whole of a deposit even when it mints almost
nothing for it.

### 2.1 The three code paths

The pool is born at its smallest legal size — one unit a side — because validation
only asks that the product be non-zero:

```python
# chain/tx.py:977-986 (docstring abridged)
amount_a = _field_int(tx.payload, "amount_a", minimum=1)
amount_b = _field_int(tx.payload, "amount_b", minimum=1)
...
if dex.initial_shares(amount_a, amount_b) <= 0:
    _fail(TxFailure.TYPE, "the initial deposit is too small to mint a share")
```

```python
# chain/dex.py:56-60
def initial_shares(amount_a: int, amount_b: int) -> int:
    """``isqrt(amount_a * amount_b)`` for a pool's first deposit."""
    if amount_a <= 0 or amount_b <= 0:
        return 0
    return isqrt(amount_a * amount_b)
```

So `create_pool(amount_a=1, amount_b=1)` is legal and makes `total_shares == 1`.

The deposit that follows can be as lopsided as it likes. `added_shares` credits
the scarcer side (`chain/dex.py:81-83`), but `_apply_add_liquidity` debits **both**
amounts in full (`chain/tx.py:1426-1438`):

```python
shares = dex.added_shares(pool.reserve_a, pool.reserve_b, pool.total_shares, amount_a, amount_b)
_debit_trade_asset(state, tx.sender, pool.asset_a, amount_a)
_debit_trade_asset(state, tx.sender, pool.asset_b, amount_b)
pool.reserve_a += amount_a
pool.reserve_b += amount_b
pool.total_shares += shares
```

The docstring on `added_shares` is candid about the excess ("the excess stays in
the pool"), and the previous audit filed the missing slippage bound as L-03
(`DEEPSEEK_AUDIT_12_3_26.md:406-437`, still open). That finding is about a
*drifting* ratio donating value. This one does not need a drift and does not need
a miner: the attacker **is** the price setter, because they own the only shares
that existed when the price was set.

### 2.2 The attack, measured

Appendix A.1 against `76fa2d2`, three transactions from the attacker and one from
the victim:

| Step | Reserves (native, C960) | `total_shares` | Attacker shares | Victim shares |
| --- | --- | --- | --- | --- |
| `create_pool(1, 1)` | `(1, 1)` | 1 | 1 | — |
| `add_liquidity(1e9, 1)` | `(1000000001, 2)` | 2 | 2 | — |
| victim `add_liquidity(1e9, 1e9)` | `(2000000001, 1000000002)` | 3 | 2 | 1 |
| attacker `remove_liquidity(2)` | `(666666667, 333333334)` | 1 | 0 | 1 |

```
create (1, 1): shares 1 reserves (1, 1) total 1
attacker add(1e9, 1): minted 1 reserves (1000000001, 2) total 2
victim  add(1e9, 1e9): minted 1 reserves (2000000001, 1000000002) total 3
attacker remove 2: got (1333333334, 666666668) reserves (666666667, 333333334) total 1
attacker net: (333333333, 666666666)
victim holds 1 share worth (666666667, 333333334)
victim net: (-333333333, -666666666)
small deposit (2, 2) mints 0 | proportional (1e9, 2) mints 1
```

The victim paid `10` ZQWX and `10` C960 (plus a fee) and owns one share of three;
their `20` coins are worth `10` coins the moment the deposit lands, and the
attacker's `1,000,000,001` native and `2` C960 came back as `1,333,333,334` native
and `666,666,668` C960 — a net profit of `3.33` ZQWX and `6.67` C960 per victim,
leaving the pool holding the victim's deposit with the victim's single share as its
only claim on it. Every unit here is consensus state: no client misbehaviour, no
timing assumption, no miner involvement.

The two ways a careful depositor might defend themselves both fail:

- **Deposit proportionally.** Against `(1000000001, 2)` with 2 shares, a perfectly
  proportional `(1e9, 2)` mints
  `min(1e9 * 2 // 1000000001, 2 * 2 // 2) == min(1, 2) == 1` share out of 3. The
  victim hands over `1e9 + 2` units and owns a third of a pool holding `2e9 + 5`:
  about `667,000,000` units against the `1,000,000,002` they paid in.
- **Deposit small.** `add_liquidity(2 COINS, 2 COINS)` mints nothing and is
  *rejected* (`the deposit is too small to mint a share`), so small depositors are
  locked out of the pool entirely until the attacker withdraws.

And nothing in the client path warns. `WalletService.build_add_liquidity`
(`wallet/service.py:413-421`) only refuses a deposit that mints zero shares; the
CLI (`cli/dex.py:559-585`) takes both amounts from the user and reports the
receipt. Neither exposes the share count, and neither can: at the skewed price,
`1` share is the *correct* answer to the deposit they asked for.

### 2.3 Remediation

Lock a minimum number of shares for the life of the pool, the way Uniswap V2 locks
its first 1,000 wei of liquidity, and give the depositor the bound they cannot
compute from the quote alone. Both changes are small and neither touches the swap
path:

1. Add `MINIMUM_LIQUIDITY` to `chain/dex.py` and refuse a pool whose
   `initial_shares(...)` is at or below it (`chain/tx.py:985`). Credit the creator
   `shares - MINIMUM_LIQUIDITY` and leave the rest unowned:
   `_apply_remove_liquidity` iterates `pool.shares`, so unattributed shares can
   never be redeemed, and `total_shares` stays large enough that the attacker
   cannot buy the pool back to a dust price: the scarce-side deposit has to clear the
   locked minimum before it mints a single share — `1,000` units in the repro's
   terms rather than `1` — and the cost of the same skew grows with
   `MINIMUM_LIQUIDITY`.
2. Add `min_shares` to `ALLOWED[TxType.ADD_LIQUIDITY]` and check it in
   `_validate_add_liquidity` (same shape as `min_amount_out` on a swap), with the
   wallet filling it from the observed ratio. That is the bound a depositor can act
   on, and it is the one the client path is missing.

A third option — requiring a large minimum initial deposit — is *not* a fix: it
only raises the cost of the attack while leaving the second depositor's share
count dependent on a price the first depositor chose.

---

## 3. H-02 (High) — the pool prices a swap at the marginal price, the block prices it at the clearing price, and the builder trusts the pool

`PROTOCOL.md` 10.7 is explicit that a block fills every order for a pool at one
price computed from the block's start-of-block reserves. The mempool does not, and
it cannot: it applies transactions one at a time, so each swap it holds is priced
against the reserves the *previous* swap left behind.

`_apply_swap` documents the split itself (`chain/tx.py:1464-1473`):

```python
"""Move a swap's fill through the pool.

``fill`` comes from the block's auction (``plan_swaps``). Without one -- the
mempool's projected state, which applies transactions one at a time to rank
them -- the swap is filled at the marginal price against the pool's current
reserves.
"""
```

That is a defensible ranking heuristic. It becomes a consensus problem because
the builder treats the projection as a *promise*: `Mempool.select_transactions`
re-validates each transaction against a state it advances the same way
(`chain/mempool.py:446-458`), and `BlockBuilder.build` passes the result straight
to `apply_block_body` (`miner/block_builder.py:276-278`), which is the path that
prices at the clearing auction (`chain/block.py:1014-1017`):

```python
# The clearing auction is fixed before any transaction is applied, from the
# state the block starts from: every swap for a pool in this block is filled
# at this one price, whatever order the block lists them in.
swap_plan = plan_swaps(work, transactions, fee_bps=params.dex_fee_bps)
```

Nothing compares the two prices. A body the pool considers valid can be one the
block refuses, and the Section 7 test that does not exist is the one that would have
caught it.

### 3.1 The repro: a round trip and the spend that follows it

Appendix A.2 — one account, three transactions against a fresh `10 / 20` ZQWX pool,
with the account starting at `1,000` ZQWX:

1. `swap(amount_in=1 ZQWX, min_amount_out=0)` — buys C960;
2. `swap(asset_in=C960, amount_in=2 C960, min_amount_out=0)` — sells back;
3. `transfer(amount=projected balance - min_fee)` — spends everything the pool
   says the round trip left.

The two prices, computed from `swap_output` and `clear_pool` directly:

```
marginal swap1 -> C960    181322178       # pool projection: 1 ZQWX buys this
marginal swap2 -> native  108687582       # priced against the pool the buy left
projected native          100008685582    # 1,000 ZQWX - 1 ZQWX + 1.08685582, net of two fees
auction out_a / out_b     181322178 / 90661089
block native              99990659089
shortfall                 18026493        # 0.18026493 ZQWX
attempt / spendable       100008684582 / 99990659089
```

Both swaps are single orders for their direction, so the auction scales nothing:
the buy pays `out_a` and the sell pays `out_b`, each computed from the
**pre-block** reserves. Sequentially, the sell is priced against a pool whose
native side has already grown by the buy, so it is worth more: the projection pays
`108,687,582` where the auction pays `90,661,089`, an 18,026,493-unit difference.
The third transaction spends the former, and the block can only fund the latter:

```
all three transactions admitted; share still 1414213562
the builder selects 3 transactions
apply_block_body refuses the same body: transaction bfd1c5b9... is invalid at height 5:
  sccpt1q8c97... cannot cover the transfer of 100008685582 with a spendable balance of
  99990659089
```

Two consequences, both measured:

- **The body is invalid — the loud half** (the case above). `BlockBuilder.build` does not catch
  `BlockValidationError`; it propagates out of `build()` into `Miner.mine_once`'s
  `except (ChainError, SccpError, ValueError)` (`node/miner.py:161-185`), which
  notes the message, moves to the next candidate miner address — each of which
  rebuilds the same body from the same pool and fails the same way — and returns
  `None`. The pool is untouched, so every later poll repeats that cycle — and because
  `_note` only logs a reason that *changed*, the second and every later failure prints
  nothing at all. Nothing in the node removes a transaction that has been selected and
  refused, and the swap `deadline_height` cannot save it: a deadline is a height, and
  the height that would expire it is the one that cannot be built.
- **A swap is silently cancelled while the pool says it filled.** Appendix A.3
  pits a victim's `swap(2 COINS in, min_amount_out=332499583)` — the exact marginal
  quote a wallet would produce — against an attacker's `swap(4 COINS in,
  min_amount_out=0)` on the same `10 / 20` pool:

  ```
  victim quote              332499583
  neighbour out_a           748592166     # one price for 6 COINS in
  victim pro-rata           249530722     # 2/6 of it
  victim fill               SwapFill(amount_in=0, amount_out=0, cancelled=True)
  ```

  The auction's share for the victim is below their floor, so
  `PoolAuction.output_for` cancels it (`chain/dex.py:243-246`): the victim's order
  takes nothing, pays its fee and consumes its nonce, and the block is valid. The
  pool's own projection said the victim received `332,499,583`, so any transaction
  the victim builds on that belief is wrong. This is not a block-invalidity vector,
  but it is the same divergence surfacing as a zero fill, and it is invisible to
  the sender until they read the receipt.

  It is also not a matter of luck. `swap_output` is concave in `amount_in`, so
  `out(x)/x > out(X)/X` for any `x < X`: whenever two orders share a direction, the
  auction's pro-rata share of the smaller one is **strictly below** the marginal
  quote every wallet computes for it. Any wallet-quoted `min_amount_out` on a swap
  that has a larger neighbour in the same block is cancelled deterministically,
  while the pool reports it as filled.

The size of the gap is not the point — it scales with the trade against the
reserves, so it can be made as small as the attacker likes and still exceed zero.
What matters is that the invariant "`select_transactions` accepted this body
implies `apply_block_body` accepts it" does not hold, and the only thing standing
between an attacker and a stalled network is that nobody has tried.

### 3.2 Impact

A stalled height, network-wide, for about 11 ZQWX. Every node gossips and admits
the same three transactions (each is valid *in the projection*), so every node's
builder fails on the same body: the epoch's miner cannot produce a block, and no
other node can produce the next one for it. The mempool is in memory only
(`node/service.py:383` constructs it with no storage), so a restart clears the
poison — and every other pending transaction with it. That restart is the only
recovery; there is no timeout, no retry cap and no "drop what the block refused"
path in the pool.

### 3.3 Remediation

The fix belongs on the builder's side. `apply_block_body` and `plan_swaps` are
correct and must not change, because they are consensus:

1. **Make the selected body self-validating.** In `select_transactions` (or in
   `BlockBuilder.build` before it commits), price the candidate set with
   `plan_swaps` against `self.tip_state` and apply it to a scratch copy exactly as
   `apply_block_body` would. On a `BlockValidationError`, drop the transaction the
   message names, re-select, and repeat, bounded by the number of pending
   transactions. What the pool returns is then, by construction, a body the chain
   accepts — the property `select_transactions`'s own docstring already claims
   ("a deterministic block body of transactions that fit the size cap").
2. **Never let a builder failure look like an empty pool.** `mine_once` catching
   the error and noting it is right, but the pool must not hand the same body back
   forever: either the retry in (1) removes the offending transaction, or the
   builder fails loudly naming the txid it could not place, so an operator can act.
3. **Optional, and larger:** teach the projection the auction, recomputing a plan
   over the pending set on each admission. That makes the pool's view of a pending
   swap agree with the block's, but it is quadratic in pool size and it is not
   needed to stop the stall.

---

## 4. M-03 (Medium) — eviction runs before the checks, so a rejected transaction still empties the queue it displaced

`add_transaction` makes room before it knows whether it will take the
transaction (`chain/mempool.py:241-262`):

```python
if self.fee_per_byte > 0:
    floor = self.fee_per_byte * size
    if tx.fee < floor:
        raise MempoolError(...)
# Evict before validating: the projection has to be the one this
# transaction will actually be applied to, and eviction rebuilds it.
self._evict_for(size, tx.sender)
try:
    validate_transaction(tx, self.params, self.projection, height=height, for_mempool=True, ...)
except TxValidationError as exc:
    raise MempoolError(f"transaction rejected ({exc.reason}): {exc}") from exc
```

Only the node's own fee policy runs before eviction. Everything the protocol
considers the real checklist — signature, nonce, balance, type rules, size cap —
runs after `_evict_for` has already removed other senders' queues
(`chain/mempool.py:190-202`), and nothing puts them back.

The comment explains why the order was chosen, and the reason is real: the
projection has to reflect the evictions the incoming transaction causes, or the
transaction is validated against a state it will never be applied to. But the
conclusion does not follow. Evicting *other* senders can only remove value those
senders would have brought into the state (their outgoing transfers, their
deposits, their sales), so a transaction that is valid against the full projection
is not made invalid by evicting someone else — the reverse is what has to be
checked, and its failure mode is one rare rejection, while the failure mode of
"evict first" is a free, repeatable, unlimited deletion primitive. The two-step
version is available and cheap: `_evict_for` returns its plan (the victim txids and
the post-eviction state), the transaction is validated against that state, and only
then is the plan applied.

### 4.1 The repro

Appendix A.4 — two senders, a pool whose byte cap fits either transaction but not
both:

```
honest pending: 1 bytes 10987
rejected with: transaction rejected (balance): sccp1q9sml8... cannot cover the
  transfer of 500000001000 with a spendable balance of 100000000000
pending after the rejection: 0
alice still pending? False
carol admitted? False
```

Alice's pending transfer is gone, and the transaction that displaced it was never
admitted: it failed its own balance check *after* the eviction. Alice's
transaction was valid at this tip, was accepted by this node, and now sits in no
pool and no block.

The same call has a second, uglier shape, because the "cannot make room" error is
raised *after* the victims are removed (`chain/mempool.py:190-202`):

```
sizes: 10987 11054 cap 11053
pending before: 1
refused with: mempool is full: 0 of 11053 bytes are pending and this transaction
  needs 11054
pending after: 0
```

The pool reports `0` pending bytes in the same error in which it explains that it
is full — because it emptied itself first and then decided the transaction did not
fit. A sender who can produce a transaction larger than the free space wipes every
other queue and is refused, in one call, with none of the protocol checks run.

### 4.2 Why it is cheap

- **Nothing is charged.** The transaction is never inserted, so it never pays its
  fee, never consumes its nonce and never occupies a slot: `max_per_sender` and the
  fee floor apply to admissions, not to attempts.
- **It scales with the attacker's largest legal payload.** A transaction may be up
  to `max_tx_bytes` — 128 KiB by default (`config.py:750`) — and the only
  pre-eviction check is that its fee covers its own size. One request that size
  deletes ~11 ordinary transfers (11 KiB of hybrid signature each, from the repro)
  from a 16 MiB pool; ~128 requests empty it.
- **Signature verification is not required to evict.** The signature is checked by
  `validate_transaction`, which is the deferred step, so a payload that cannot be
  signed at all still triggers the eviction.
- **It targets honest transactions preferentially.** With every transaction at
  `min_fee`, the ranking in `_evict_for` is `1 / size`, so the largest honest
  transactions go first (I-05).

### 4.3 Remediation

Make eviction a decision, not a side effect:

1. `_evict_for` returns the victim txids and the total they free instead of calling
   `remove_transaction`, or takes a `commit` flag the caller sets after validation.
2. `add_transaction` validates against the post-eviction projection (a copy with
   the victims removed), and only on success removes them and admits.
3. If admission fails, remove nothing: a rejected admission must leave
   `transactions` and `transaction_bytes` exactly as it found them.
4. Rank by what a builder actually values. With flat fees the honest tie-break is
   oldest first, or a per-sender byte share; `1/size` evicts exactly what a builder
   wants most (I-05).

A cheap partial fix is to validate *before* eviction and accept the rare
false-negative — a transaction that only becomes invalid because of an eviction it
caused is then rejected instead of the pool being emptied.

---

## 5. L-04 (Low) — `PROTOCOL.md` 10.1 and 10.7 promise more than the pool delivers

Three sentences, each quoted exactly, each true only of the code path it does not
name:

> Validation order is fixed and identical in both places: schema, network, sender
> key and signature, nonce, fee, balance, type rules, size (`max_tx_bytes`).
> Blocks rerun the whole checklist from scratch, so a mempool bug cannot make an
> invalid block valid.
> — `PROTOCOL.md:914-919`

The checklist is the same in both places, and the second sentence is true: an
invalid block is still rejected. What 10.1 does not say is what happens when the
*pool* is the thing that is wrong — the builder gets no block at all (H-02), so
"cannot make an invalid block valid" is cold comfort. And the paragraph reads as a
description of `add_transaction`, which is the pool's admission path; that path
performs a *state change* (`_evict_for`) before it starts the checklist (M-03), so
a rejection there is not the no-op the paragraph implies.

> A node applies the auction in `chain/tx.py: plan_swaps` and `chain/dex.py:
> clear_pool`; the block validator computes it before applying any transaction, so
> every node derives the same fills.
> — `PROTOCOL.md:1246-1249`

Every node does derive the same fills *in validation*. The mempool — the one
component that decides what goes into the block, and the one a wallet asks about
its pending order — never calls `plan_swaps` at all (`chain/mempool.py:446-458`
applies transactions one at a time, which is the branch `_apply_swap` documents at
`chain/tx.py:1464-1473`). `PROTOCOL.md` 10.7 should say so, because the two prices
are not the same number and the difference is the whole of H-02.

> a swap whose share is cancelled still pays its fee … a client that wants
> certainty re-signs with a wider `min_amount_out` rather than assuming a fill
> — `PROTOCOL.md:1257-1261`

Cancellation is deliberate, documented and fine. The advice is not actionable as
long as the pool reports the cancelled swap as filled: the wallet's view of the
result, and of the balance its next transaction is built on, comes from
`mempool.projection`, which has already paid out the cancelled order.

None of this is a code defect on its own — it is the reason H-02 and M-03 were not
caught by reading the specification, and it is worth one paragraph in section 10.1
("the pool is a ranking heuristic, not a price") and one in section 10.7 ("the
auction is computed at build time, by the builder as well as the validator") so the
next reader does not take the current wording as an invariant the code holds.

---

## 6. I-05 (Info) — the eviction ranking evicts what a builder wants most

`_evict_for` documents its intent (`chain/mempool.py:161-167`): "Eviction is by fee
per canonical byte, lowest first with the txid as the tie-break, so a pool under
pressure keeps what a builder would pick first."

```python
per_byte = entry.tx.fee / max(1, entry.size)   # chain/mempool.py:182
```

Every ordinary transaction pays exactly `min_fee` (`config.py:724`; the wallet and
the CLI do not offer a fee knob, and `_validate_transaction` only requires the
floor). So for a pool of honest traffic the ranking is not a fee market, it is
`1 / size`:

- a 128 KiB transaction outranks every 11 KiB transfer, and can never be evicted
  by one;
- the transactions a miner most wants to include — pool creations, registrations,
  token registrations, multi-asset transfers, anything with a large signature
  payload — are the first to go;
- the attacker in M-03 does not even need to be large to win the ranking, only
  larger than its victims.

If the intent is to keep what a builder would pick, the proxy has to be something
the builder actually sorts on. `select_transactions` orders by fee per byte too, so
the two agree — and both are wrong in the same direction, which is why the
divergence never shows up as a test failure. With flat fees the honest tie-break is
oldest first (or per-sender byte share, which also blunts M-03), and the fee market
only appears once clients can bid.

---

## 7. Why the suite is green

Every test that touches one of these paths stops exactly one step short of the
combination that fails. That is not four coincidences; it is what a suite built
around each component's own contract looks like once the defect lives *between* two
contracts.

**H-01.** `test_dex.py` pins the arithmetic and pins it at ratios that are not
skewed: `test_add_liquidity_is_proportional_to_the_pool` computes
`added_shares(native, token, before, extra_native, extra_token)` at
`test_dex.py:169` on a pool created with `10` and `20` ZQWX (`:154`), where `isqrt`
is large and truncation is one unit. `test_wallet_dex.py:70` and
`test_chain_genesis.py:274` assert `total_shares == initial_shares(...)` — a
tautology with respect to this bug, because it restates the definition instead of
bounding it. No test creates a pool at the smallest accepted pair and then deposits
into it, so `isqrt` never returns `1`, and no test asserts a lower bound on the
shares a deposit mints for a given value, which is the property `MINIMUM_LIQUIDITY`
would restore.

**H-02.** The suite knows the two prices differ and only pins the block side.
`test_two_swaps_in_one_block_pay_the_same_price_whatever_their_order`
(`test_dex.py:222`) settles through `plan_swaps` and then asserts, at `:252-253`,

```python
single = swap_output(10 * COINS, 20 * COINS, COINS, DEVNET.dex_fee_bps)
assert forward[2][bob.address] - 100 * COINS != single
```

— the clearing price is *not* the marginal price, stated as a guarantee. The mempool
is never asked for its opinion in that test: it calls `plan_swaps` directly, the way
`apply_block_body` does. The one test that goes through the pool with a swap
(`test_swap_commit.py:543`) selects a *single*-transaction body, where the sequential
and clearing prices coincide by definition. So the property that is missing has a
one-line statement — for any pool state and any set of pending transactions,
`apply_block_body(select_transactions(...))` must not raise — and no test states it.
`tests/e2e/test_testnet_resilience.py:711-724` gets closest, and it moves *transfers*
under a byte budget, never swaps.

**M-03.** Eviction is tested only with newcomers that are admitted.
`test_pool_pressure_evicts_the_cheapest_whole_queue_and_then_stops`
(`test_chain_mempool.py:521`) builds three queues, fills the pool to its cap, adds a
`rich` transaction that fits after eviction, and asserts that the two cheap
transactions left together and that no further queue was touched. The newcomer is
valid in every assertion; there is no test that adds a transaction the eviction makes
room for and the checklist then rejects, so "the pool is unchanged after a
rejection" is untested. The other rejection test,
`test_the_byte_cap_refuses_a_transaction_the_pool_cannot_hold` (`:497`), refuses a
*same-sender* queue, which returns the `mempool is full` error before eviction is even
attempted (Appendix A.4, second shape, is the version where the pool empties itself
and still refuses).

**L-04 and I-05** are documentation and policy, and neither has a test that could
fail by construction.

The general lesson is worth more than the three specific gaps: a component's test
suite cannot cover an interface it does not call. The pool's tests never call
`apply_block_body`; the block's tests never call `select_transactions`. The
regression test that closes H-02 is a *joint* one, and it belongs with the fix.

---

## 8. Reproducing, and the baseline

Nothing in this report changes a source file. The four repros in Appendix A were
copied into `tests/unit/` one at a time, run, and deleted again; the baseline below
is the tree as committed at `76fa2d2` plus this report.

```sh
# Baseline -- green before and after this audit, no source file changed.
.venv/bin/ruff check src tests
.venv/bin/ruff format --check src tests
.venv/bin/mypy src
.venv/bin/pytest -q      # addopts -ra -q -m 'not engine and not adversarial and not slow
                         #                   and not network and not container'
```

```
All checks passed!
234 files already formatted
Success: no issues found in 108 source files
1860 passed, 12 deselected, 2 warnings in 58.09s
```

Clearing the marker deselection (`.venv/bin/pytest -o addopts= -q`) runs the 12
`engine`/`adversarial`/`slow`/`network`/`container` tests as well: `1868 passed, 4
skipped, 2 warnings in 67.08s`. Both runs exit 0; the two warnings are a third-party
`StarletteDeprecationWarning` and a `pytest` warning about
`tests/unit/test_light.py::test_params` returning a value. The timings move by a
second or two between runs; the counts do not.

The numbers above come from the `pytest` console script rather than `python -m pytest`,
which is what CI runs and what `pyproject.toml` documents (`[tool.pytest.ini_options]`,
whose `pythonpath = [".", "tests"]` is what lets the tests import the root-level
`deploy` package).

The repros assert the *behaviour*, not the bug, so they pass against the shipped
code — which is the point of writing them that way. A.1 asserts the measured steal
(`+333,333,333`, `+666,666,666`), A.2 asserts the 18,026,493-unit shortfall and the
refusal, A.3 asserts that the pool credits the quote (`332,499,583`) while the block
pays `0`, and A.4 asserts `pool.transactions == {}` after a rejection. To re-run
them:

```sh
# copy the Appendix A listings into tests/unit/ as test_zz_audit_*.py, then
.venv/bin/pytest tests/unit/test_zz_audit_*.py -o addopts= -q -s
# 4 passed
```

The listings are `ruff`-clean and `ruff format`-clean as printed, so the copied files
pass the baseline commands above unchanged.

A.1 is a plain script rather than a test (`.venv/bin/python calc_h01.py`) because it
only needs the consensus helpers, not a chain; A.2 and A.3 are two tests in one file
(`test_zz_audit_swap_selection.py`); A.4 is two tests in another
(`test_zz_audit_eviction.py`). They print their measurements, so `-s` is what makes
them useful.

---

## 9. What to do first

In the order I would ship them, each with the cheapest patch that removes the
finding rather than moving it:

1. **H-02, the builder.** One commit, two changes, no consensus rule touched:
   - `BlockBuilder.build` (`miner/block_builder.py:200-325`) retries selection now
     that it knows what the block rejected. The smallest version that is still
     self-validating: on `BlockValidationError`, drop the offending txid from the
     pool and select again, up to a small bound; if the bound is hit, raise.
   - `Miner.mine_once` (`node/miner.py:161-185`) must not reduce that error to a
     `_note` and a `None`. `_note` logs only when the reason *changes*
     (`:216-224`), so a body the pool produced and the block refused is logged once
     and then silently re-failed by every candidate address, on every poll: the
     operator sees one line and a chain that is not advancing. A failed build caused
     by the node's own pool deserves a `CRITICAL` and a dropped transaction, not a
     debug note.
   The regression test is the joint one from Section 7:
   `apply_block_body(select_transactions(...))` over a body that contains a swap and
   a transaction spending its proceeds.
2. **H-01, the initial share price.** `MINIMUM_LIQUIDITY` burned on the first
   deposit (Uniswap V2's `1e3`, scaled to this chain's precision), plus a
   `min_shares` field on `add_liquidity` so the depositor, not the `isqrt`, decides
   what a one-share mintage means. Both are consensus changes and both need an
   activation height. Until they land, the cheap mitigation is a
   `_validate_create_pool` floor far above `1`: it does not close the attack (the
   attacker can fund the skew from a legitimately-sized pool) but it removes the
   one-unit pool that makes the steal free.
3. **M-03, eviction.** `_evict_for` returns its victims instead of removing them;
   `add_transaction` validates against the post-eviction projection and commits the
   removal only on success (Section 4.3).
4. **L-04, the specification.** Two paragraphs in `PROTOCOL.md` 10.1 and 10.7: the
   pool is a ranking heuristic, not a price; the auction is computed at build time by
   the builder as well as by the validator. Cheap, and it is what makes the next
   reader look for H-02 instead of assuming it away.
5. **I-05, the ranking.** Fold into (3) — with flat fees the honest tie-break is
   oldest first.

---

## 10. The five surfaces added to the scope, and why they are clean

The first draft of this report excluded proofs, finality, the HTLC bridge, the
wallet KDF path and the node's rate limits. They are in the scope now, so this
section says what that means. Each was read for the shape the three defects above
share — a boundary that one component checks and another relies on — and each one
came back clean. A clean entry here is a record of what was read, not a proof of
safety, so every entry names the files and line ranges, the guard a hostile input
has to cross, the state transition behind it, and the test that pins both. The
suites these five sections name are green on `76fa2d2`: `.venv/bin/pytest` over the
twelve of them is **321 passed, 1 warning in 4.39 s** — Section 8's command with a
different file list and the marker deselection cleared (`-o addopts= -q`).

### 10.1 Proofs

Two documents, one property: the verifier recomputes what it can and believes no
field it could have derived itself.

`protocol/verification.py: verify_win_proof` (`:121-471`) is ordered cheapest check
first (`:3-8`) and refuses at the first failure with a stable reason
(`ProofFailure`, `:68-83`). Everything a claimant chose is rebuilt from something
else: `match_id` from the two seats (`:226-235`), the colour draw from the beacon
(`:236-237`), the opening from the line the beacon selected (`:239-297`),
`game_hash`, result, termination and plies from the PGN replay (`:365-406`), the
move commitment from the replayed SAN stream (`:393-398`), and `proof_id` from
three of its own fields (`:451-463`). A proof naming a variant the caller's
registry does not list is a **context** error, not a silent fall-through to a
built-in of the same name (`:153-165`) — that divergence was a real finding in the
previous audit (D-04), and the guard is still in front of the check rather than
behind it. Duplicates are looked up in the chain's own sets (`:465-469`), which is
the only place they can be.

`light/proofs.py` makes the opposite bet, and correctly: the client supplies the
root, the document only supplies a path. `verify_state_proof` compares the
document's claimed root with the verified header's (`:137-142`) and then verifies
against *that* root; it re-canonicalises the leaf value and compares the bytes
(`:164-172`), so a prover cannot spell the same number differently; it refuses a
value attached to an absence proof (`:155-161`); and it turns an `IndexError` out
of the trie verifier into a rejected proof rather than a traceback (`:150-154`).
`verify_body_proof` pins the txid the caller asked about (`:226-230`) and treats
`count` as a consistency claim rather than a fact (`:214-218`). The wire models
bound what the verifier would otherwise have to bound itself: a step's `nbits` at
`PATH_BITS - 1` (`:44-53`), and a branch prefix checked against its own `nbits`
(`:189-196`).

Not read, and not claimed: the chess engine's move generation, and whether a
replayed game was *played well*. The protocol deliberately does not arbitrate
quality (`verification.py:9-12`), so neither does this section.

Pinned by `tests/unit/test_verification.py`, `tests/unit/test_pairing.py`,
`tests/unit/test_light.py` (the proof cases, `:524-722`) and
`tests/unit/test_state_tree.py`.

### 10.2 Finality

`chain/finality.py` is the one place where this chain signs a statement about an
*earlier* block, so the questions are what is signed, who may sign it, what a
signature weighs, and what a contradiction costs.

- **What is signed** is `H("sccp/v1/checkpoint", {network, height, block_hash})`
  with the checkpoint header's own finality set excluded from the hash (`:3-12`,
  `:72-79`). A block cannot commit to signatures over itself, so the attestations
  ride in a later header, where that header's ordinary hash covers them.
- **Binding** is checked rather than assumed: an attestation's network, height and
  hash must equal the checkpoint the chain supplied (`:170-171`, `:185-190`), and
  the checkpoint must be older than the block carrying it and sit on an epoch
  boundary (`:172-176`).
- **Weight** is bonded capital, not a headcount: `3 * attested >= 2 * total`
  (`:14-19`, `:147-151`), with a zero total returning `False` instead of dividing
  by nothing, and a devnet whose `min_bond` is zero weighting every eligible seat
  once (`:140-143`).
- **Who may sign** is the eligible roster read from the checkpoint's own state, not
  from the block that carries the signatures (`:115-121`, `:124-144`). The case
  where those two disagree is exactly where this file used to raise `KeyError` out
  of `weights[signer]`: a seat slashed inside its own epoch is still named by the
  roster snapshot, so `:196-205` refuses it as a `FinalityError`. That is the one
  member of this class this codebase has already had, and the fix sits in front of
  the lookup rather than around it.
- **Duplicates** are refused per set (`:191-192`), and re-finalising a height must
  name the hash already final there (`:240-248`).
- **The contradiction** costs the whole bond. `validate_equivocation` (`:262-307`)
  requires exactly the payload keys `EQUIVOCATION_KEYS` allows (`:44`), one
  signer, one height, two *different* hashes, and both signatures verified against
  the account's registered public key before `apply_equivocation` (`:310-322`)
  burns anything — so a burn is always evidence-backed. It also drops the
  account's witness record, because `bonded` backs every role on that account.

A below-threshold set is a legal block that finalises nothing (`:18-19`,
`:238-239`): signatures accumulate, they do not have to arrive together. That is
the property a reader is most likely to mistake for a gap, and it is deliberate.

Pinned by `tests/unit/test_chain_finality.py`, including
`test_a_seat_slashed_at_the_checkpoint_cannot_attest_it` (`:323`) and
`test_a_finalised_checkpoint_refuses_a_heavier_conflicting_branch` (`:150`).

### 10.3 The HTLC bridge

Two legs, and only one of them is consensus. `bridge/config.py:1-8` states the
split: chain id, contract address and confirmation depth are deployment facts an
operator sets by environment, and "the only thing consensus enforces is the SCCP
HTLC itself". Everything below is read against that split — the question is never
"does the node trust Ethereum", it is "can the SCCP leg be taken without the ETH
leg having happened, or taken twice".

**The SCCP leg** (`chain/tx.py`). The lock id is `H("sccp/v1/htlc", {from, nonce})`
(`:327-334`), so a lock is addressable by its own creation and cannot be replayed
onto another sender's. `_validate_htlc_lock` (`:1149-1161`) refuses unknown payload
keys, a hashlock that is not a 32-byte digest, a timelock at or before the current
height, a beneficiary that is not an address on this network, a non-positive
amount, and a sender who cannot cover amount plus fee. `_validate_htlc_claim`
(`:1164-1185`) requires a live record, the beneficiary as the claimant — not the
sender, and not a passer-by — a height strictly below the timelock,
`sha256(preimage) == hashlock`, and a fee. The refund (`:1188-1204`) is the same
shape mirrored: sender only, timelock reached, fee paid. Both appliers
(`:1607-1641`) move the asset exactly once and write a terminal status, and a closed
record keeps its preimage and closing height (`chain/state.py:958-959`), which is
what makes a second claim on it a `WINDOW` failure rather than a re-read.

One asymmetry is deliberate and documented where it happens: a **native** claim or
refund may pay its fee out of the amount being released (`:1128-1146`), because a
bridge taker holds no ZQWX by construction — while a token HTLC still needs native
balance for the fee, exactly like every other token transaction.

**The ETH leg** is admitted off-consensus, so these checks are the client's and the
chain trusts none of them. `check_eth_timelock` (`bridge/eth.py:185-203`) refuses a
lock in the past or more than seven days out, at the third of the three places a
lock can be created. `verify_lock` (`:526-549`) compares every field the take
named — depositor, beneficiary, hashlock, timelock, amount — and requires the lock
to still be open. `verify_lock_receipt` (`:390-432`) requires a successful receipt
*to the configured contract, from the depositor*, at or beyond the configured
confirmation depth (`:414-415` refuses a depth below one), which is what turns "the
ETH is locked" into a fact rather than an announcement. The order book bounds the
one lever a taker has: `MAX_TAKES_PER_TAKER = 3` (`bridge/orders.py:44-56`) exists
because a take is a free signature that pins an order; `_prune` drops a take as soon
as the ETH leg's wall-clock timelock passes, so the order it pinned is free again
(`:431-450`); and every mutation holds an `RLock` because the routes run on worker
threads and `submit_take` awaits an RPC between reading the order and recording the
take (`:409-424`). The book is
explicitly not an authority: "a maker's ZQWX is protected by the HTLC on chain, not
by admission here" (`:421-423`).

Not read, and not claimed: `contracts/EthHtlc.sol` as a contract (that is its own
audit), and the Keccak/RLP/ECDSA internals of `bridge/evm.py` — correctness there is
fixed by external vectors (the EIP-155 worked example, the `EthHtlc` selectors),
not by reading.

Pinned by `tests/unit/test_wallet_htlc.py` (builders and every lock/claim/refund
precondition, `:63-318`), `tests/unit/test_bridge_orders.py`,
`tests/unit/test_bridge_eth.py`, `tests/unit/test_bridge_evm.py`,
`tests/unit/test_bridge.py`, and `tests/unit/test_chain_state.py` for the record
invariants.

### 10.4 The wallet KDF path

`crypto/wallet.py` is the only place a passphrase becomes a key, and the only input
to it an attacker chooses is the file. `KeyfileHeader` therefore bounds the header
before anything is derived: `KdfParams.check_bounded` (`:120-140`) requires `n` in
`[2**10, 2**20]`, `r <= 16`, `p <= 4` and `n * r <= 2**23` — the last because
scrypt's memory is `128 * n * r`, so the product is the only figure that predicts
the cost, and the ceiling is 1 GiB (`:87-100` records the measured
`n=2**19, p=524287` that motivated it). Shape — `n` a power of two, positive `r`
and `p` — is checked at construction (`:114-118`), so a malformed header cannot
reach the bound check in a shape that makes it meaningless. The bound is applied in
`KeyfileHeader` (`:251`), the one path both the reader and the writer take, so this
wallet cannot emit a file it would then refuse, and the order is **validate, then
derive**. `derive_key` (`:170-190`) stays unbounded on purpose and says so in its
own docstring; it also checks the salt length and NFKD-normalises the passphrase
(`:165-167`) so a file written on one platform opens on another.

The profile is the expensive one (`DEFAULT_KDF`, `n=2**17`, 128 MiB per guess,
`:146-151`) with `FAST_KDF` confined to tests (`:153-154`), and
`MIN_PASSPHRASE_CHARS = 12` is labelled for what it is — a usability floor, not an
entropy bound (`:156-162`). Keyfile version 2 is the only version accepted and the
only scheme is hybrid Ed25519 + ML-DSA-65 (`:69-73`); version 1 is retired rather
than supported.

This is also a previously filed item: the 2026-11-29 finding L-03 ("keyfile KDF cost
unbounded"), recorded as fixed at `DEEPSEEK_AUDIT_12_3_26.md:97` and at
`crypto/wallet.py:106-140`. The guard is still where that fix put it, in the loader
*and* in the writer, which is exactly what the tests below assert from both sides.

Pinned by `tests/unit/test_wallet.py`:
`test_the_loader_bounds_what_a_header_may_cost` (`:340`, all four axes plus the
`n*r` product), `test_the_writer_cannot_emit_a_keyfile_it_would_refuse` (`:369`),
`test_default_kdf_is_the_hard_profile` (`:326`), `test_invalid_kdf_params` (`:335`),
`test_derive_key_is_salt_bound` (`:318`).

### 10.5 Gossip and request rate limits

`node/abuse.py` is a token bucket per client in front of the routes that "run real
work before it can say no" (`:1-23`): writes at 20/s with a burst of 100, and a
**separate** guard for the light-client proof reads at 50/s with a burst of 200
(`:44-60`, `:160-166`), so a wallet paging headers cannot spend its own write budget
and a writer cannot starve a reader (`node/service.py:268`, `node/api/ledger.py:72`,
`node/api/light.py:60`, `:77`). The bucket table is bounded at 4096 clients and
pruned twice — full-and-stale first, oldest-seen as a backstop (`:144-157`) — so the
limiter is not itself an unbounded map. Bodies are capped per route before parsing
(`node/app.py: ROUTE_BODY_LIMITS`, `:48-72`), with `/v1/tx` raised to the network's
own `max_tx_bytes` when the app is created (`:308`), so the transport never refuses
a transaction consensus would accept.

The identity a bucket is keyed on is the interesting part, because it must not be
forgeable: `client_identity` (`:93-111`) uses the socket peer, unless the operator
opts in with `SCCP_TRUST_PROXY` — and even then it reads only the **rightmost**
`X-Forwarded-For` entry, and only when the socket peer is in `forwarded_allow_ips()`
(loopback by default). A caller that reaches the port directly, with any header it
likes, is still keyed on its own address.

`node/p2p.py` bounds the relay the same way: fanout 4 (`:68-69`), a 4096-entry dedupe
cache per gossip kind (`:77-78`), at most 4 concurrent outbound requests per
broadcast (`:86-92`, the previous audit's D-03), 2 slots per host and 4 per /24 or
/64 in the untrusted peer table (`:98-102`), 3 failures before a 300-second ban
(`:71-75`), and a pull-sync budget of 16 requests of 200 blocks (`:80-84`).

None of this is consensus, and — the part that matters for this report — none of it
bounds M-03. The guard is per source address, which costs an attacker nothing to
change, and `POST /v1/tx` spends its token *before* the mempool is touched, which is
the one thing a limiter cannot fix: `add_transaction` evicts before it validates, so
a rejected 128 KiB transaction has already cost a queue. One address at the default
20 writes/s is 2.5 MiB/s of eviction, so the 16 MiB pool (`chain/mempool.py:28`)
still empties in seconds, and a second address is a second bucket. Section 4.3's
reordering is the fix; a lower rate is not.

Pinned by `tests/unit/test_api.py`:
`test_the_write_routes_are_rate_limited_per_client` (`:1058`),
`test_the_proof_routes_are_rate_limited_per_client` (`:1035`) and
`test_a_trusted_proxy_header_is_ignored_unless_it_is_opted_into` (`:1077`), with
`tests/unit/test_gossip.py` for the relay bounds.

### 10.6 What this section does not say

It does not say these five surfaces are safe. It says that a reader of the scope
line in this report can now tell "we looked and found nothing" from "we did not
look", and that each clean entry names its files, its guard and its test so the next
pass starts from a narrower question than this one did. The defects in this report
are not in any of them: H-01 and H-02 are the pool's arithmetic and the pool's
pricing, M-03 is the order of two calls in admission, and neither the KDF bounds nor
the rate limits move their cost or their fix.

---

## 11. Fix status (0.64.0)

Every finding in this report is closed in `0.64.0`. This section records where,
which test would have caught it, and what the fix deliberately did not do.

| Finding | Status | Where |
| --- | --- | --- |
| H-01 | Fixed | `chain/dex.py` gains `MINIMUM_LIQUIDITY = 1_000`, `locks_minimum_liquidity`, `creator_shares`, `deposit_amounts`; `chain/tx.py` refuses a `create_pool` at or below the floor, credits the creator the mint less the floor, adds the optional `min_shares` to `add_liquidity` (in `ALLOWED`), and `_apply_add_liquidity` debits only what the minted shares are worth; `wallet/service.py` defaults `min_shares` to the quoted mint and `cli/dex.py` exposes `--min-shares`; `chain/state.py` relaxes the `Pool` invariant to "attributed shares at most the total" |
| H-02 | Fixed | `miner/block_builder.py: _priced_body` applies the candidate body with the real `apply_block_body` on a scratch state, drops the txid the chain named, and re-selects, bounded by `pending_transaction_count + 1`; `chain/block.py: apply_block_body` and `_fail` carry that txid; `errors.py: BlockValidationError` gains the `txid` keyword |
| M-03 | Fixed | `chain/mempool.py`: `_evict_for` became the pure `_evictable`, `add_transaction` validates against `_rebuild(exclude=victims)` and drops the victims only once the newcomer passes; the "mempool is full" text now reports the pool as it stands |
| L-04 | Fixed | `PROTOCOL.md` 10.1 (the pool is a ranking heuristic, not a price, and admission's one addition to the checklist), 10.2 (`create_pool`/`add_liquidity` rows), 10.6 (the locked floor, the exact charge, `min_shares`, the genesis exemption), 10.7 (the builder prices the auction too), 14 (eviction ranking and atomicity) |
| I-05 | Fixed | `chain/mempool.py: _evictable` ranks by `(queue's lowest fee, newest arrival, txid)` instead of fee per canonical byte |

**The tests that would have caught them.** H-01 is
`test_dex.py::test_a_first_depositor_cannot_skew_the_pool_or_keep_the_excess`
(the ladder from A.1, now asserting the attacker gains nothing and the victim's
shares are priced at the pool's own ratio), with
`test_a_depositor_keeps_the_unused_side_of_a_lopsided_deposit`,
`test_removing_every_owned_share_leaves_the_locked_floor_in_the_pool` and
`test_a_deposit_states_its_own_floor_on_shares` for the three edges the fix
introduces, and `test_wallet_dex.py` for the builder's default. H-02 is
`test_block_builder.py::test_a_body_the_chain_refuses_is_priced_before_it_is_sealed`,
which reproduces A.2 end to end -- the pool admits the round trip and the transfer
that spends its projection, `apply_block_body` refuses the same body and names the
transfer, and the builder seals the remaining two swaps and advances the chain.
M-03 and I-05 are `test_chain_mempool.py::
test_a_rejected_admission_leaves_the_pool_exactly_as_it_was` (unsigned, unaffordable
and oversized newcomers, each leaving `transactions`, `transaction_bytes` and the
projection untouched),
`test_a_queue_is_ranked_by_its_cheapest_transaction` and
`test_eviction_prefers_the_newest_queue_when_the_fees_tie`. The M-03, I-05 and
H-02 tests were each run against the reverted source and fail there; the H-01 tests
fail on the pre-fix arithmetic for the reasons A.1 measured (a one-share mintage at
a skewed price) and import the new helpers, so they cannot pass without the fix.

**What the fixes do not do.** `MINIMUM_LIQUIDITY` is a module constant, not a
`NetworkParams` field, so `rules_hash` and every genesis hash are unchanged: a
0.63.1 node and a 0.64.0 node agree on genesis and on all recorded history, and
disagree only about new `create_pool`/`add_liquidity` transactions. Moving the
floor into `NetworkParams` -- which is what would make the disagreement visible at
connect -- is a genesis-invalidating change and belongs with an activation height,
not with this patch; until then a mixed network splits on the first pool
transaction, so nodes are upgraded together. Genesis pools are exempt from the
floor on purpose (their deposit is committed by the genesis hash, and what a *later*
depositor is charged is priced exactly either way). Finally, the pool still prices
a pending swap at the marginal price: H-02 was fixed in the builder, which now
refuses to seal a body the chain would not accept, not by making the projection
agree with the auction -- so a wallet's pending swap proceeds remain provisional,
which `PROTOCOL.md` 10.1 and 10.7 now say.


## Appendix A — the four repros

Throwaway. None of this is committed: each listing was copied into `tests/unit/`,
run against `.venv` at `76fa2d2`, its printed output copied here, and the file
deleted before the baseline in Section 8 was taken. The listings assert the
*behaviour*, so they pass on the shipped code; the numbers below the listing are the
record of what that behaviour is.

### A.1 — the deposit ladder (H-01)

`chain/tx.py` computes every share figure through these three helpers
(`:985`, `:1001`, `:1019` for validation, `:1411`, `:1431`, `:1445` for application),
so this script *is* the state transition, without a chain around it.

```python
from sccp.chain.dex import added_shares, initial_shares, removed_amounts

U = 1_000_000_000
a_spent_n, a_spent_t = 1 + U, 1 + 1  # create (1, 1) then add (1e9, 1)
shares = initial_shares(1, 1)
total, ra, rb = shares, 1, 1
print("create (1, 1): shares", shares, "reserves", (ra, rb), "total", total)

minted = added_shares(ra, rb, total, U, 1)
ra, rb, total = ra + U, rb + 1, total + minted
print("attacker add(1e9, 1): minted", minted, "reserves", (ra, rb), "total", total)

v_dep_n, v_dep_t = U, U
minted = added_shares(ra, rb, total, v_dep_n, v_dep_t)
ra, rb, total = ra + v_dep_n, rb + v_dep_t, total + minted
print("victim  add(1e9, 1e9): minted", minted, "reserves", (ra, rb), "total", total)

get_n, get_t = removed_amounts(ra, rb, total, 2)
ra, rb, total = ra - get_n, rb - get_t, total - 2
print("attacker remove 2: got", (get_n, get_t), "reserves", (ra, rb), "total", total)
print("attacker net:", (get_n - a_spent_n, get_t - a_spent_t))

left_n, left_t = removed_amounts(ra, rb, total, 1)
print("victim holds 1 share worth", (left_n, left_t))
print("victim net:", (left_n - v_dep_n, left_t - v_dep_t))

small = added_shares(1000000001, 2, 2, 200000000, 200000000)
prop = added_shares(1000000001, 2, 2, 1000000000, 2)
print("small deposit (2, 2) mints", small, "| proportional (1e9, 2) mints", prop)
```

```
create (1, 1): shares 1 reserves (1, 1) total 1
attacker add(1e9, 1): minted 1 reserves (1000000001, 2) total 2
victim  add(1e9, 1e9): minted 1 reserves (2000000001, 1000000002) total 3
attacker remove 2: got (1333333334, 666666668) reserves (666666667, 333333334) total 1
attacker net: (333333333, 666666666)
victim holds 1 share worth (666666667, 333333334)
victim net: (-333333333, -666666666)
small deposit (2, 2) mints 0 | proportional (1e9, 2) mints 1
```

The last line is the part worth keeping: a deposit that is *exactly* proportional to
the poisoned reserves still mints `1` — one share of three, for `10` ZQWX and two
units of C960 — while a small deposit (`2` ZQWX and `2` C960) mints nothing and is
refused outright. The victim cannot fix this from the wallet side, because
`added_shares` is `min(by_a, by_b)` and the binding term is the `1e9`-to-`1` cliff on
the scarce side. Funding the second side does not help either: the ratio stays the
attacker's to choose while `total_shares` is `1`.

### A.2 — the shortfall, end to end (H-02)

`tests/unit/test_zz_audit_swap_selection.py`, part one. The preamble is shared with
A.3.

```python
"""Temporary audit repro: mempool prices swaps differently from a block (delete after)."""

from __future__ import annotations

from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any

import pytest

from sccp.chain.block import apply_block_body
from sccp.chain.dex import NATIVE_ASSET, swap_output
from sccp.chain.dex import pool_id as derive_pool_id
from sccp.chain.mempool import Mempool
from sccp.chain.state import State, TokenRecord
from sccp.chain.tx import apply_transaction, sign_transaction, validate_transaction
from sccp.config import C960, C960_ASSET_ID, C960_VARIANT, DEVNET
from sccp.crypto.address import encode_address
from sccp.errors import BlockValidationError
from sccp.protocol.models import Transaction, TxType

COINS = 100_000_000
HEIGHT = 5
START = 1_700_000_000


def _state(accounts: Mapping[str, Any]) -> State:
    state = State(params=DEVNET, height=HEIGHT - 1, timestamps=[START])
    state.tokens[C960_VARIANT] = TokenRecord(
        name=C960_VARIANT,
        variant=C960,
        owner=next(iter(accounts.values())).address,
        registered_at_height=0,
    )
    for account in accounts.values():
        entry = state.ensure(account.address)
        entry.public_key = account.keypair.public_key_hex
        entry.balance = 1_000 * COINS
        entry.assets[C960_ASSET_ID] = 100 * COINS
    return state


def _tx(keypair: Any, kind: TxType, nonce: int, payload: dict[str, object]) -> Transaction:
    unsigned = Transaction(
        network=DEVNET.network_id,
        type=kind,
        sender=encode_address(keypair.public_key_bytes, DEVNET),
        nonce=nonce,
        fee=DEVNET.min_fee,
        payload={"public_key": keypair.public_key_hex, **payload},
    )
    return sign_transaction(keypair, unsigned)


def test_the_pool_and_the_block_price_a_swap_set_differently(
    protocol_accounts: Mapping[str, Any],
) -> None:
    state = _state(protocol_accounts)
    lp = protocol_accounts["alice"]
    bob = protocol_accounts["bob"]
    pool_id = derive_pool_id(NATIVE_ASSET, C960_ASSET_ID)

    create = _tx(
        lp.keypair,
        TxType.CREATE_POOL,
        0,
        {"asset_b": C960_ASSET_ID, "amount_a": 10 * COINS, "amount_b": 20 * COINS},
    )
    validate_transaction(create, DEVNET, state, height=HEIGHT)
    apply_transaction(state, create, height=HEIGHT)
    reserves = (state.pools[pool_id].reserve_a, state.pools[pool_id].reserve_b)
    print("\nreserves", reserves)

    pool = Mempool(params=DEVNET, tip_state=state)
    pool.add_transaction(
        _tx(
            bob.keypair,
            TxType.SWAP,
            0,
            {
                "pool_id": pool_id,
                "amount_in": 1 * COINS,
                "min_amount_out": 0,
                "deadline_height": HEIGHT + 5,
            },
        )
    )
    pool.add_transaction(
        _tx(
            bob.keypair,
            TxType.SWAP,
            1,
            {
                "pool_id": pool_id,
                "asset_in": C960_ASSET_ID,
                "amount_in": 2 * COINS,
                "min_amount_out": 0,
                "deadline_height": HEIGHT + 5,
            },
        )
    )
    projected_native = pool.projection.account(bob.address).balance
    projected_token = pool.projection.asset_balance(bob.address, C960_ASSET_ID)
    print("marginal round trip leaves", (projected_native, projected_token))

    # Bob spends the native the pool's own projection says the round trip earned.
    pool.add_transaction(
        _tx(
            bob.keypair,
            TxType.TRANSFER,
            2,
            {"to": lp.address, "amount": projected_native - DEVNET.min_fee},
        )
    )
    print("all three transactions admitted; share still", state.pools[pool_id].total_shares)

    chosen = pool.select_transactions(height=HEIGHT)
    print("the builder selects", len(chosen), "transactions")

    work = state.copy()
    work.height = HEIGHT
    work.timestamps = [*work.timestamps, START + 600]
    with pytest.raises(BlockValidationError) as excinfo:
        apply_block_body(work, DEVNET, SimpleNamespace(height=HEIGHT), tuple(chosen))
    print("apply_block_body refuses the same body:", excinfo.value)
```

```
reserves (1000000000, 2000000000)
marginal round trip leaves (100008685582, 9981322178)
all three transactions admitted; share still 1414213562
the builder selects 3 transactions
apply_block_body refuses the same body: transaction bfd1c5b97e0d7e8881c43c8a50039fad512f648269a76c2c23a2d2c41854658d is invalid at height 5: sccpt1q8c97qs6ehcm6c6aw6pwlqjt9jlmqgdjxfsvq4vu7k6jsysfkwme79lm4gn cannot cover the transfer of 100008685582 with a spendable balance of 99990659089
```

Three things to notice. The transfer is refused for `100,008,685,582` against a
spendable `99,990,659,089` — the `18,026,493` gap, and it is the *whole body* that is
refused, not just that transaction. The pool admitted all three, `select_transactions`
returned all three, and no test in the suite asks the block to agree. And the
projection's `total_shares` (`1,414,213,562`) is the untouched pre-pool figure,
because a swap does not mint shares: the pool's error is in the reserves it carries
between two swaps, not in the pool maths itself.

### A.3 — the cancelled fill the pool reports as paid (H-02, second shape)

Same file, second test. The victim accepts exactly the quote a wallet would have
given it; the attacker's order is four times larger and pays the floor fee, so it is
selected *after* the victim and the clearing price is set by both of them together.

```python
def test_a_large_neighbour_cancels_a_tight_quoted_swap_the_pool_calls_filled(
    protocol_accounts: Mapping[str, Any],
) -> None:
    state = _state(protocol_accounts)
    lp = protocol_accounts["alice"]
    victim = protocol_accounts["bob"]
    attacker = protocol_accounts["carol"]
    pool_id = derive_pool_id(NATIVE_ASSET, C960_ASSET_ID)

    create = _tx(
        lp.keypair,
        TxType.CREATE_POOL,
        0,
        {"asset_b": C960_ASSET_ID, "amount_a": 10 * COINS, "amount_b": 20 * COINS},
    )
    validate_transaction(create, DEVNET, state, height=HEIGHT)
    apply_transaction(state, create, height=HEIGHT)
    pool_state = state.pools[pool_id]
    quoted = swap_output(pool_state.reserve_a, pool_state.reserve_b, 2 * COINS, DEVNET.dex_fee_bps)
    print("\nreserves", (pool_state.reserve_a, pool_state.reserve_b), "quote", quoted)

    pool = Mempool(params=DEVNET, tip_state=state)
    victim_swap = Transaction(
        network=DEVNET.network_id,
        type=TxType.SWAP,
        sender=encode_address(victim.keypair.public_key_bytes, DEVNET),
        nonce=0,
        fee=DEVNET.min_fee * 4,
        payload={
            "public_key": victim.keypair.public_key_hex,
            "pool_id": pool_id,
            "amount_in": 2 * COINS,
            "min_amount_out": quoted,
            "deadline_height": HEIGHT + 5,
        },
    )
    pool.add_transaction(sign_transaction(victim.keypair, victim_swap))
    pool.add_transaction(
        _tx(
            attacker.keypair,
            TxType.SWAP,
            0,
            {
                "pool_id": pool_id,
                "amount_in": 4 * COINS,
                "min_amount_out": 0,
                "deadline_height": HEIGHT + 5,
            },
        )
    )
    credited = pool.projection.asset_balance(victim.address, C960_ASSET_ID) - 100 * COINS
    print("the pool credits the victim", credited, "C960")

    chosen = pool.select_transactions(height=HEIGHT)
    print("the builder selects", len(chosen), "transactions")

    work = state.copy()
    work.height = HEIGHT
    work.timestamps = [*work.timestamps, START + 600]
    apply_block_body(work, DEVNET, SimpleNamespace(height=HEIGHT), tuple(chosen))
    paid = work.asset_balance(victim.address, C960_ASSET_ID) - 100 * COINS
    print("the block pays the victim", paid, "C960")
    print(
        "victim nonce",
        work.account(victim.address).nonce,
        "spent",
        1_000 * COINS - work.account(victim.address).balance,
    )
    assert credited == quoted
    assert paid == 0
```

```
reserves (1000000000, 2000000000) quote 332499583
the pool credits the victim 332499583 C960
the builder selects 2 transactions
the block pays the victim 0 C960
victim nonce 1 spent 4000
```

The block applies the body without complaint — this is the *quiet* half of H-02,
and the half that L-04's advice ("re-sign with a wider `min_amount_out`") cannot
reach. The victim's order is cancelled (pro-rata it would have received
`249,530,722` against a `332,499,583` quote), it pays its `4,000` fee and burns its
nonce and its `2` ZQWX comes straight back, all of which is deliberate and
documented. What is not documented is that the pool's projection already credited the
quote: the wallet's balance, and the next transaction it builds, are computed from
`332,499,583` tokens the victim never received. That is why the same defect is a
liveness bug rather than a pricing bug: the cancelled swap is *self-consistent* on
chain, and only the pool disagrees.

### A.4 — the eviction that outlives the rejection (M-03)

`tests/unit/test_zz_audit_eviction.py`, both shapes. Neither needs a chain either —
only a `State` and a `Mempool` — so the whole file is here. (The prose between the
two snippets is not part of it: they are two top-level functions in one file,
separated by two blank lines.)

```python
"""Throwaway audit repros: eviction runs before validation (delete me)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest

from sccp.chain.mempool import Mempool
from sccp.chain.state import State, TokenRecord
from sccp.chain.tx import sign_transaction, tx_size
from sccp.config import C960, C960_ASSET_ID, C960_VARIANT, DEVNET
from sccp.errors import MempoolError
from sccp.protocol.models import Transaction, TxType

COINS = 100_000_000
HEIGHT = 5
START = 1_700_000_000


def _state(accounts: Mapping[str, Any]) -> State:
    state = State(params=DEVNET, height=HEIGHT - 1, timestamps=[START])
    state.tokens[C960_VARIANT] = TokenRecord(
        name=C960_VARIANT,
        variant=C960,
        owner=next(iter(accounts.values())).address,
        registered_at_height=0,
    )
    for account in accounts.values():
        entry = state.ensure(account.address)
        entry.public_key = account.keypair.public_key_hex
        entry.balance = 1_000 * COINS
        entry.assets[C960_ASSET_ID] = 100 * COINS
    return state


def _tx(
    account: Any,
    nonce: int,
    amount: int,
    to: str,
    *,
    asset: str | None = None,
) -> Transaction:
    payload: dict[str, Any] = {
        "public_key": account.keypair.public_key_hex,
        "to": to,
        "amount": amount,
    }
    if asset is not None:
        payload["asset"] = asset
    unsigned = Transaction(
        network=DEVNET.network_id,
        type=TxType.TRANSFER,
        sender=account.address,
        nonce=nonce,
        fee=DEVNET.min_fee,
        payload=payload,
    )
    return sign_transaction(account.keypair, unsigned)


def test_a_rejected_transaction_still_evicts_the_pool(protocol_accounts: Mapping[str, Any]) -> None:
    state = _state(protocol_accounts)
    alice = protocol_accounts["alice"]
    bob = protocol_accounts["bob"]
    carol = protocol_accounts["carol"]

    honest = _tx(alice, 0, 1 * COINS, bob.address)
    broke = _tx(carol, 0, 5_000 * COINS, bob.address)  # carol holds 1000 COINS
    pool = Mempool(
        params=DEVNET,
        tip_state=state,
        max_bytes=tx_size(honest) + tx_size(broke) - 1,
    )
    pool.add_transaction(honest, height=HEIGHT)
    print("\nhonest pending:", len(pool.transactions), "bytes", pool.transaction_bytes)
    with pytest.raises(MempoolError) as caught:
        pool.add_transaction(broke, height=HEIGHT)
    print("rejected with:", caught.value)
    print("pending after the rejection:", len(pool.transactions))
    print(
        "alice still pending?",
        any(e.tx.sender == alice.address for e in pool.transactions.values()),
    )
    print("carol admitted?", any(e.tx.sender == carol.address for e in pool.transactions.values()))
    assert pool.transactions == {}
```

```
honest pending: 1 bytes 10987
rejected with: transaction rejected (balance): sccpt1q9sml8lxn8dsuy9rzjvjjh0g7vvhuucsndx35chu08y2eh0pfs4eq2sssgs cannot cover the transfer of 500000001000 with a spendable balance of 100000000000
pending after the rejection: 0
alice still pending? False
carol admitted? False
```

The transaction that emptied the pool was rejected for *balance* — checked after
eviction — and `carol` held `1,000` ZQWX while asking to send `5,000`. She never had
the funds, so the balance check that would have stopped her ran last; the eviction
ran first, nothing was charged, and no nonce was consumed. Repeat with a fresh
keypair and a payload sized to the pool cap.

`test_a_sender_can_empty_the_pool_and_still_be_refused` is the second shape, and the
one that makes I-05 concrete: `carol`'s transaction is *larger* than the pool can
hold at all, so the eviction drops the honest transaction and the admission still
fails, with an error message that reports an empty pool.

```python
def test_a_sender_can_empty_the_pool_and_still_be_refused(
    protocol_accounts: Mapping[str, Any],
) -> None:
    state = _state(protocol_accounts)
    alice = protocol_accounts["alice"]
    bob = protocol_accounts["bob"]
    carol = protocol_accounts["carol"]

    honest = _tx(alice, 0, 1 * COINS, bob.address)
    big = _tx(carol, 0, 1, bob.address, asset=C960_ASSET_ID)
    pool = Mempool(params=DEVNET, tip_state=state, max_bytes=tx_size(big) - 1)
    print("\nsizes:", tx_size(honest), tx_size(big), "cap", pool.max_bytes)
    pool.add_transaction(honest, height=HEIGHT)
    print("pending before:", len(pool.transactions))
    with pytest.raises(MempoolError) as caught:
        pool.add_transaction(big, height=HEIGHT)
    print("refused with:", caught.value)
    print("pending after:", len(pool.transactions))
    assert pool.transactions == {}
```

```
sizes: 10987 11054 cap 11053
pending before: 1
refused with: mempool is full: 0 of 11053 bytes are pending and this transaction needs 11054
pending after: 0
```

"0 of 11053 bytes are pending" is the pool reporting its own damage: it evicted the
only transaction it held to make room for one that could never fit, and the error a
caller sees describes the state *after* the damage rather than before it.
