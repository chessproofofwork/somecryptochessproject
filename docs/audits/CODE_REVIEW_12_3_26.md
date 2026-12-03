# Code review — 2026-12-03 (light client, state tree, mainnet schedule)

| | |
| --- | --- |
| **Reviewer** | Cline (AI-assisted review), steered and spot-checked by the project owner |
| **Date** | 2026-12-03 |
| **Target** | commit `bbbf515` (branch `main`, version `0.54.1`) |
| **Scope** | The delta since `58e0afc` (the last audited commit, `0.52.0`): `src/sccp/light/**` (new), `src/sccp/node/api/light.py` (new), `src/sccp/chain/state_tree.py` (new), the light-client additions in `src/sccp/node/service.py`, and every file the new code reads a consensus rule from -- `src/sccp/chain/{block,chain,difficulty,state}.py`, `src/sccp/miner/block_builder.py`, `src/sccp/config.py`, `tests/unit/{test_light,test_state_tree,test_chain_difficulty,test_chain_state}.py` |
| **Out of scope** | `src/web/**`, `deploy/**`, `contracts/**`, the bridge, the relay under load, chess/engine correctness, the economics of bonds and rewards, and the gossip path beyond confirming the 2026-11-29 findings are closed |
| **Method** | Line-by-line review of the new modules against `docs/design/PROTOCOL.md` sections 12-13 and the light-client section; every consensus constant traced from `config.py` into the code that consumes it; seven proof-of-concept scripts run against this commit (reproduced in Appendix A); the full test suite plus `ruff` and `mypy` |
| **Baseline** | `ruff check src tests` -> `All checks passed!`; `mypy src` -> `Success: no issues found in 102 source files`; `pytest -q` -> **1748 tests, exit 0**, one third-party `StarletteDeprecationWarning` (Section 5 shows the run). Green before and after this review: nothing below is caught by the suite as it stands. |

The light client is the interesting part of this window, because it is the first
code in the tree that *re-derives* a consensus rule instead of merely applying
it. A full node computes the retarget from state it built itself, so a mistake
there is invisible until someone else recomputes it; a light client recomputes
it from headers alone, which is exactly the mirror that shows where the two
disagree. This review found the mirror does show something: on **mainnet** the
full node and the light client compute different difficulties from the same
headers, starting at height 40, because the node keeps an 11-timestamp window and
the retarget interval is 40. That is H-01, and it is the one finding that has to
be fixed before mainnet genesis rather than after.

The two Medium findings are robustness, not consensus: a malformed state proof
raises `IndexError` out of a verifier whose contract is `StateError` /
`LightClientError` (M-02), and the new proof route walks the whole chain on every
request (M-03). The rest is documentation and dead code.

---

## 1. Summary

| ID | Severity | Area | Finding |
| --- | --- | --- | --- |
| H-01 | **High** | Consensus / mainnet | `MAX_RECENT_TIMESTAMPS = 11` is a *header-validation* window that is also used as the *retarget* window (`chain/block.py:1103`, `miner/block_builder.py:271`), but mainnet's `retarget_interval` is 40 (`config.py:740`). `next_difficulty` returns the parent difficulty unchanged when it is handed fewer samples than the interval (`chain/difficulty.py:137`), so the full node's difficulty **never retargets on mainnet**, while the light client -- which keeps `max(MTP_WINDOW, retarget_interval)` timestamps (`light/headers.py:298`) -- does. At the first mainnet retarget (height 40) the light client refuses an honest header and stops syncing. Verified at heights 40/80/120/160/200, and end to end through `HeaderChain.add`. |
| M-02 | Medium | Trie verifier | `state_tree.verify` reads the turn bit *before* it checks that the position exists: a step with `nbits = 256` (accepted by the wire model, `light/proofs.py:44`) or any step pair that reaches bit 256 raises **`IndexError`**, which is not `StateError` and so is not converted to `LightClientError` by `light/proofs.py:142`. A node can crash a light client with an exception type outside its documented contract, and the "walks past the end of a key's path" guard at `chain/state_tree.py:441-442` is unreachable in exactly the cases it was written for. |
| M-03 | Medium | HTTP / availability | `GET /v1/body/proof/{txid}` walks the adopted chain from the tip and hashes every body item (`node/service.py:1706-1710`), and `NodeService.transaction` does the same (`:1616-1626`), with no index and no cache; an unknown id always takes the worst case. `main_chain()` allocates a fresh list on every call (`chain/chain.py:158-160`). Unauthenticated, unthrottled (the write guard covers writes only), and growing with chain height. |
| L-04 | Low | Light client | `HttpLightTransport._get_json` calls `response.json()` outside its `try` (`light/client.py:242`), so a node (or a captive portal, or a misrouted proxy) that answers `200` with HTML makes `LightClient.state()` / `LightClient.transaction()` raise **`json.JSONDecodeError`** -- a bare `ValueError`, not the `LightClientError` the module promises. The headers path escapes this only because `_page` happens to catch `ValueError` (`:129`), which also mislabels a transport failure as "malformed header page". |
| I-05 | Info | Documentation | `PROTOCOL.md:2038-2040` says a light client checks that a header's timestamp is "no further than `future_drift` ahead of the wall clock". `HeaderChain` checks the median time past only (`light/headers.py:213-222`); neither `future_drift` nor `median_time_span` exists anywhere in `src/`, and the node's own bound is `MAX_FUTURE_SECONDS` (`chain/block.py:95,603`). |
| I-06 | Info | Light client | `HeaderChain` retains every header it verifies (`light/headers.py:97`, append at `:296`, never truncated), which is what lets it replay the retarget at any height; the reduced `LightHeader` record that makes this affordable is documented at `:68-74`. At mainnet's 600 s blocks that is ~52,600 headers/year, a few MB/year -- fine on a desktop, worth knowing on a phone, and worth a pruning story before the client ships to one. |
| I-07 | Info | Node API | `NodeService.headers` special-cases `from_height == 0` into a branch that computes the same slice (`node/service.py:1642`), and `HeaderPage.genesis_hash` is served on every page (`:1636`) but never read by the client, which verifies the height-0 header itself. |
| I-08 | Info | Node API | `GET /v1/transactions/{txid}` documents "a mempool-only transaction is not found here" and a body in the record (`node/api/chain.py:152-156`); the service answers mempool hits (`service.py:1608-1615`) and `TransactionRecord` has no body field (`node/models.py:460-468`). |

Severity is the one the previous audits use: **High** is "fix before mainnet
genesis, or the chain is wrong"; **Medium** is "a remote party can make a node or
a client misbehave, or spend its resources, without breaking consensus"; **Low**
is "a real defect with a narrow trigger"; **Info** is an observation, a hardening
note or a documentation mismatch.

The headline finding is a *divergence*, not a crash: nothing in H-01 lets anyone
forge a header, a block or a proof, and a full node that never talks to a light
client keeps validating its own chain consistently -- it just validates it
against a difficulty that never moves. What H-01 costs is (a) mainnet's
difficulty schedule, which is frozen at `k=3, seal_bits=16` no matter what the
hash rate does, and (b) every light client on mainnet, which stops at height 40
the first time the schedule would have moved. Both are free to fix now and
expensive to fix after mainnet genesis (see the migration note in H-01's
remediation).

---

## 2. Status of the 2026-11-29 findings

Re-checked against `bbbf515`. Only the items this window's diff could have
disturbed were re-checked; the rest are unchanged and were not re-reviewed.

| Prior | Status | Evidence |
| --- | --- | --- |
| H-01 anyone can burn a proof or txid and suppress its relay | **Fixed** | The dedupe entry is rolled back when `apply_gossip` refuses the object (`node/service.py:1950-1958`, `GossipCache.forget`), and the regression is pinned end to end by `tests/unit/test_gossip.py::test_a_refused_envelope_does_not_burn_its_object_id` (`:501`) and `::test_a_rejected_transaction_does_not_burn_the_wallets_copy` (`:528`). |
| M-02 `POST /v1/gossip` bypasses the write guard and the proof limiter | **Fixed** | The route now spends a guard token and runs behind its own limiter (`node/api/node.py:86-89`); that limiter is deliberately separate from the proof one, as the report asked. |
| L-03 keyfile KDF cost unbounded | Not re-reviewed | Outside this window's diff (`crypto/wallet.py` unchanged). |
| L-04 wallet origin serves no CSP / framing / referrer header | Not re-reviewed | `deploy/**` and `src/web/**` are out of scope for this pass. |
| I-05 `/v1/gossip` docstring over-promised | **Fixed** | `node/api/node.py:67-84` now states that the envelope signature is checked only when the sender's key is known, and that the object is otherwise applied on the strength of its own signature. |
| I-06 secrets arrive through argv and the environment | Not re-reviewed | `src/sccp/cli/**` unchanged in this window. |

---

## 3. Findings

### H-01 (High) — On mainnet the full node never retargets, and the light client does

**Where.** `src/sccp/chain/state.py:45`, `src/sccp/chain/block.py:1103`,
`src/sccp/chain/block.py:610-620`, `src/sccp/miner/block_builder.py:103-109`,
`src/sccp/chain/difficulty.py:135-138`, `src/sccp/light/headers.py:298-300`.

**What happens.** `State.timestamps` is documented as "the last
`MAX_RECENT_TIMESTAMPS` block timestamps" (`state.py:945-946`) and it is
`MAX_RECENT_TIMESTAMPS = 11` (`state.py:45`). It is filled by applying a block:

```python
# chain/block.py:1103
work.timestamps = [*work.timestamps, header.timestamp][-MAX_RECENT_TIMESTAMPS:]
```

That single field has two consumers with different requirements. The median time
past needs 11 samples (`MTP_WINDOW`, `protocol/beacon.py:54`), so 11 is right for
it. The retarget needs `retarget_interval` samples:

```python
# chain/difficulty.py:135-138
if height <= 0 or height % params.retarget_interval != 0:
    return current
if len(timestamps) < params.retarget_interval:
    return current
```

Both the node (`_check_difficulty`, `block.py:614-620`) and the miner
(`BlockBuilder.next_difficulty`, `block_builder.py:103-109`) pass
`state.timestamps` into that function. When `retarget_interval > 11` the second
`return current` fires at **every** retarget height, so difficulty is carried
forward forever. The shipped parameters are:

| network | `retarget_interval` | `MAX_RECENT_TIMESTAMPS` | retarget fires? |
| --- | --- | --- | --- |
| testnet (`config.py:691`) | 10 | 11 | yes |
| devnet (`config.py:774-775`, inherits testnet, `retarget_enabled=False`) | 10 | 11 | disabled |
| **mainnet (`config.py:740`)** | **40** | **11** | **no** |

Testnet has `retarget_interval = 10`, which fits inside the 11-entry window, and
devnet inherits testnet wholesale with retargeting switched off, so neither
network can express the bug: every existing test of the schedule passes and the
mainnet configuration is the one case that is never exercised. The light client,
written later and from the protocol text rather than from `State`, keeps the right
window:

```python
# light/headers.py:298-300
keep = max(MTP_WINDOW, self.params.retarget_interval)
if len(self._timestamps) > keep:
    del self._timestamps[: len(self._timestamps) - keep]
```

So on mainnet the light client replays a retarget at every multiple of 40 and the
full node does not. `next_difficulty` then returns two different answers for the
same height, and `HeaderChain.add` rejects the honest header:

```
difficulty: header declares k=3 seal_bits=0, the schedule says k=4 seal_bits=1
```

**Impact.** Two distinct problems, both mainnet-only:

1. **The mainnet schedule is inert.** `seal_bits` and `k` never move from their
   genesis values (`wins_required=3`, `seal_bits=16`). A hash rate above or below
   target changes nothing; the chain does not respond to the one signal the
   protocol uses to price a block. The property `PROTOCOL.md:1415-1419` states --
   "a chain mined faster than `target_block_seconds` is answered with a higher
   `k`" -- does not hold on the network that needs it.
2. **No light client can sync mainnet past height 40.** The client treats the
   first divergence as a forged header (`LightFailure.DIFFICULTY`) and stops. A
   client that cannot follow the canonical chain cannot verify a balance, and
   from the client's side the failure looks exactly like an attack -- retrying,
   trying another node, or reporting the node as malicious are all wrong
   responses to a rule that the network itself is not applying.

A full node is self-consistent, so the chain does not halt and no equivocation is
possible: two honest nodes agree with each other. That is why this is High and
not Critical -- nothing is forgeable, one rule is simply never applied, and the
tool that checks it disagrees with the network.

**Evidence.** `poc_light_sync_mainnet.py` (Appendix A.1) builds a synthetic
mainnet header chain, computes each header's difficulty the way a full node does
(with the 11-timestamp window `State` keeps), offers it to a real `HeaderChain`,
and stops at the first refusal:

```
retarget_interval = 40 MAX_RECENT_TIMESTAMPS = 11
height 0 accepted, k=3 seal_bits=0
height 40: light client REFUSED the full node's header -> difficulty: header declares k=3 seal_bits=0, the schedule says k=4 seal_bits=1
  full node schedule (11 timestamps): k=3 seal_bits=0
  light client schedule (40 timestamps): k=4 seal_bits=1
  chain stopped at height 39
```

The script clears `params.genesis_hash` so its synthetic height-0 header is
accepted as genesis; that is the only change it makes to mainnet parameters, and
the rule under test (`retarget_interval = 40`) is untouched.

`poc_frozen_mainnet.py` (Appendix A.2) isolates the disagreement -- a node fed the
window `State` keeps and a client fed the window `HeaderChain` keeps, both mainnet
parameters, both starting from the same genesis difficulty, with the clock stepped
six times faster than `target_block_seconds` so a retarget *must* fire:

```
full node, 11 timestamps retained: [(40, 3, 16), (80, 3, 16), (120, 3, 16), (160, 3, 16), (200, 3, 16)]
light client, 40 timestamps retained: [(40, 4, 17), (80, 5, 18), (120, 6, 19), (160, 7, 20), (200, 8, 21)]
```

Every row is a height where the two implementations must agree and do not: the
node's difficulty sits at the genesis values for 200 blocks of six-fold-fast
blocks, while the client's walks the schedule -- `4/17` at height 40 and a further
step at every retarget after it. (The script passes `last_k_change_height=None` to
both, so the whole of the divergence is the window length.)

**Remediation.** Two changes, either of which fixes the divergence; take both,
because the first alone leaves a silent trap for the next consumer of
`state.timestamps`.

1. **Size the window from the parameters.** Keep the two rules separate -- median
   time past needs `MTP_WINDOW` samples and the retarget needs
   `retarget_interval` -- and derive the retention from the parameters. The
   natural home is `chain/difficulty.py`, which already takes `NetworkParams` and
   already owns the schedule:

   ```python
   # chain/difficulty.py
   from sccp.protocol.beacon import MTP_WINDOW

   def recent_timestamp_window(params: NetworkParams) -> int:
       """How many block timestamps the chain must retain for its own rules."""
       return max(MTP_WINDOW, params.retarget_interval)
   ```

   `block.py:1103` becomes
   `work.timestamps = [*work.timestamps, header.timestamp][-recent_timestamp_window(params):]`
   (`params` is already in scope in `_apply`) and `block_builder.py:271` does the
   same through `self.params`. `MAX_RECENT_TIMESTAMPS` is exported
   (`state.py:1833`); retire it, or keep it as the MTP-sized default, but nothing
   that feeds `next_difficulty` may use it.
2. **Make a short retarget window an error, not a no-op.** `difficulty.py:137` is
   the reason this was invisible: a schedule that cannot be evaluated answers
   "no change", which is a valid answer only at a non-retarget height. At a
   retarget height the window must be full, so raising turns the bug into a
   failing test on the first mainnet-shaped block:

   ```python
   window = list(timestamps)[-params.retarget_interval:]
   if len(window) < params.retarget_interval:
       raise StateError(
           f"height {height} is a retarget height but only {len(window)} of "
           f"{params.retarget_interval} timestamps are available"
       )
   ```

   The node and the miner both raise, which is the right outcome: a node that
   cannot evaluate its own schedule should stop rather than mine a block it
   cannot validate. This changes
   `tests/unit/test_chain_difficulty.py::test_retargeting_waits_for_a_full_window`,
   which currently pins the no-op as intended behaviour; it should become
   `test_a_retarget_with_a_short_window_is_an_error`.

**Tests to add.** There is no mainnet retarget test in the suite at all. The
cheapest useful one is a table over the shipped networks asserting that every
`NetworkParams` with `retarget_enabled` satisfies
`recent_timestamp_window(params) >= params.retarget_interval`, which pins the
invariant for any network added to `config.py` later. The second replays a
synthetic 41-header mainnet chain through both the node's schedule and
`HeaderChain.add` and asserts the client accepts what the node produced; it fails
at height 40 today and passes after the fix.

**Migration note.** A node that already stores a mainnet-shaped chain holds 11
timestamps in its snapshot, so after the fix its first retarget still sees a short
window until 40 blocks have been applied (with remediation 2 in place it stops
instead of silently skipping). `restore_chain` should backfill the window from the
stored block headers. Mainnet genesis has not happened, so the practical migration
is "land this before genesis" -- but it belongs in the changelog, because a
testnet snapshot replayed under mainnet parameters would hit exactly this.

**Why the suite is green.** `tests/unit/test_chain_difficulty.py` imports only
`DEVNET` and `TESTNET` (`:18`) and builds its fixtures from `TESTNET.model_copy`
(`:22-23`), whose `retarget_interval` is 10; no test builds a chain under mainnet
parameters, and no test compares the node's window with the light client's.
`tests/unit/test_light.py` uses devnet throughout. The only mainnet-shaped data in
the suite are the parameter values themselves.

---

### M-02 (Medium) — A state proof can raise `IndexError` out of the trie verifier

**Where.** `src/sccp/chain/state_tree.py:436-442` (and `_bit`, `:103-105`),
`src/sccp/chain/state_tree.py:455`, `src/sccp/light/proofs.py:44,140-143`.

**What happens.** `verify` walks the proof's steps, records the direction it took
at each level, and advances `depth`:

```python
# chain/state_tree.py:436-442
for nbits, sibling in proof.steps:
    if len(sibling) != 32:
        raise StateError("a state proof step needs a 32-byte sibling digest")
    shape.append((depth, nbits, _bit(path, depth + nbits), sibling))
    depth += nbits + 1
    if depth > PATH_BITS:
        raise StateError("a state proof walks past the end of a key's path")
```

The bit is read *before* `depth` moves and *before* the "walks past the end"
check, and `_bit` indexes the path raw:

```python
# chain/state_tree.py:103-105
def _bit(path: bytes, index: int) -> int:
    return (path[index >> 3] >> (7 - (index & 7))) & 1
```

`PATH_BITS` is 256 and `path` is 32 bytes, so bit 256 is `path[32]`. The wire
model permits `nbits == 256` (`light/proofs.py:44`,
`Field(ge=0, le=PATH_BITS)`), so a proof whose first step declares `nbits: 256`
reads bit 256 at depth 0 and raises `IndexError: index out of range`. The same
happens at any later level: a step with `nbits = 255` is accepted (`depth`
becomes 256, which is not `> PATH_BITS`), and *the next step*, whatever its
`nbits`, reads bit 256 or beyond. Two ways in, both reachable from the wire.

`LightClient`'s proof path catches `StateError` and `SerializationError` only:

```python
# light/proofs.py:140-143
try:
    committed = verify_state_trie(bytes.fromhex(state_root), document.key, proof)
except (StateError, SerializationError) as exc:
    _fail(LightFailure.PROOF, f"state proof does not verify: {exc}")
```

`IndexError` is neither, so it escapes `LightClient.state()` as an unhandled
exception, from a document the client validated as a well-formed
`StateProofDocument`. Whatever wraps the client -- a CLI verb, a wallet, a
service -- gets an `IndexError` instead of a `LightClientError` with a failure
code, and the two guards written for this shape are unreachable for it:
`state_tree.py:441` (the walk check) and `state_tree.py:455`
(`depth + nbits > PATH_BITS` for the branch), because the exception fires before
either is evaluated.
**Impact.** A node can make a light client throw an exception outside its
documented contract by answering one proof request with a `steps` array whose
`nbits` reaches 256. The trigger is one integer field. Nothing in the proof
*forges* anything -- an attacker gains no value, no header, no acceptance -- so
this is not a soundness bug; it is a robustness bug on the boundary where a light
client is meant to be at its most careful. The realistic consequences are (a) a
client process that dies or enters an error state on a hostile node, and (b) a
misleading debugging trail: `IndexError` reads as "the client has a bug", and it
does, but the bug is in the verifier's argument order, not in the client's logic.

The same shape is worth noting for anyone else who calls `verify`: it is exported
and used on restoration paths, and a caller that trusts `StateError` as the only
refusal can be surprised the same way. The caller that feeds it untrusted input is
the light client.

**Evidence.** `poc_trie_indexerror.py` and `poc_deepest.py` (Appendices A.3 and
A.4), against this commit:

```
root a1c373ccc481074463188669fb093ab2a5a0fe8a5bb1fac8fe838a08d0b86d65
trie verify raised IndexError : index out of range
wire path raised IndexError : index out of range
```

```
steps=[255] -> StateError: a state proof does not lead to the given root
steps=[255, 0] -> IndexError: index out of range
steps=[256] -> IndexError: index out of range
```

The first line of the second block is the other half of the picture: `[255]` alone
is *contained* and answered with an ordinary `StateError` (root mismatch), which
is why the bug is easy to miss -- the one-step shape looks handled. `[255, 0]` and
`[256]` raise.

**Remediation.** Validate the whole shape before reading a single bit, and state
the invariant as "the bit a step needs must exist". The smallest correct change
moves the guard above the `_bit` call and turns it into a `>=`:

```python
for nbits, sibling in proof.steps:
    if len(sibling) != 32:
        raise StateError("a state proof step needs a 32-byte sibling digest")
    if depth + nbits >= PATH_BITS:
        raise StateError("a state proof walks past the end of a key's path")
    shape.append((depth, nbits, _bit(path, depth + nbits), sibling))
    depth += nbits + 1
```

A step reads the bit at `depth + nbits`, and that bit must exist, so the largest
legal value is `PATH_BITS - 1` -- hence `>=`, not `>`. With the guard first,
`[255]`, `[255, 0]` and `[256]` all become `StateError`, which
`light/proofs.py:142` already converts to `LightClientError(LightFailure.PROOF)`.

A defensive `except (StateError, SerializationError, IndexError)` in
`light/proofs.py` is not a substitute, but it is cheap insurance against the next
indexing bug in the verifier. If it is added it needs a comment saying why,
because catching `IndexError` broadly can hide programming errors.

Tighten the wire model as well if the format allows it: a step at `nbits == 256`
can never be valid, and the branch prefix has the same ceiling, so
`StateProofStep.nbits` could be `le=PATH_BITS - 1` and `StateProofBranch.nbits`
likewise. That turns an `IndexError` into a validation error at request parsing,
which is where a malformed document belongs.

**Tests to add.** Three cases in `tests/unit/test_state_tree.py`: `nbits=256` at
depth 0 raising `StateError`; `[255, 0]` raising `StateError`; and a property test
that any proof whose steps reach `PATH_BITS` is refused with `StateError` and never
with another exception type, over every `nbits` in `0..256` -- 257 cheap cases,
and the general guard for the whole family.

**Why the suite is green.** The tests build proofs from real trees
(`StateTree.proof`), where `depth + nbits` is always `< PATH_BITS` by
construction, so the out-of-range read is unreachable from a tree this code
produced. It is only reachable from a proof a *node* produced for a *client*, and
no test crosses that boundary with a hostile document.

---

### M-03 (Medium) — The light-client routes re-hash the whole chain body per request

**Where.** `src/sccp/node/service.py:1697-1727` (`body_proof`), `:219-227`
(`_body_items`), `:1606-1627` (`transaction`), `:1641`
(`headers`), `src/sccp/chain/chain.py:158-160` (`main_chain`),
`src/sccp/node/api/light.py:53-54` (the route).

**What happens.** `GET /v1/body/proof/{txid}` has no index to consult, so it
searches the adopted chain from the tip and materialises the body of every block
it passes:

```python
# node/service.py:1706-1711
for stored in reversed(self.chain.main_chain()):
    items = _body_items(stored.block)
    if digest not in items:
        continue
    index = items.index(digest)
    root = body_root(items)
```

`_body_items` does not read stored ids -- it *recomputes* them:

```python
# node/service.py:221-225
items: list[str] = []
if block.coinbase is not None:
    items.append(txid(block.coinbase))
items.extend(txid(transaction) for transaction in block.transactions)
items.extend(proof.proof_id for proof in block.proofs)
```

`txid()` is a SHA-256 over canonical JSON of the transaction, so one request costs
a full re-serialisation and re-hash of every transaction in every block from the
tip back to the match -- plus a `main_chain()` list allocation
(`chain.py:158-160`) that copies the whole chain's references first. An unknown id
always takes the worst case, because nothing short-circuits: the loop runs to
genesis and then raises `NotFoundError`.

`NodeService.transaction` (`:1616-1626`) has the same shape with the iteration
reversed -- `main_chain()` is genesis-first, so it walks from the *oldest* block
and re-hashes coinbase and transactions until it finds the id. A wallet polling
for the transaction it just submitted pays for the whole chain every time until
the block that carries it arrives, and pays the whole chain again if it polls a
txid that was never mined.

Neither route is behind a limiter, and neither is a write, so the write guard does
not see them:

```python
# node/api/light.py:53-54 (abridged)
@app.get("/v1/body/proof/{txid}", response_model=BodyProofView, tags=["light"])
def body_proof(txid: str) -> BodyProofView:
    return service.body_proof(txid)
```

Both handlers are `def`, so FastAPI runs them on the shared AnyIO threadpool --
the same pool the sync read routes use -- which means a burst also delays
`/v1/state`, `/v1/headers` and the rest of the read surface.

**Impact.** The cost of one read grows linearly with chain height and with the
number of transactions per block, and the work is quadratic in the worst abuse
case (N requests over an N-height chain). The two routes that a light client and
a wallet must be able to call in a loop -- proof and transaction lookup -- are the
two most expensive routes in the service, and an unauthenticated caller can drive
them without limit. On devnet and testnet the numbers are trivial; the concern is
that this is the shape that ships, and the fix is much cheaper now than after the
state grows.

This is a Medium rather than a High because it is availability, not correctness:
the answers are right, they are just expensive, and an operator can put a proxy in
front of a public node today (the repo's own deployment does exactly that for the
wallet origin). It is not Info because there is no correct way for a client to
avoid the cost -- it cannot ask for less work than the route does.

**Evidence.** The cost is structural and visible in the code; a timing measurement
would need a chain large enough to be interesting, and this review did not build
one, so the claim here is the complexity, not a benchmark. The relevant sizes are
in the code: `_body_items` is called once per block on the path from the tip, and
its `txid()` calls are proportional to that block's transaction count.

**Remediation.** Three options, in increasing order of work; the first is enough
to remove the amplification, the second is the one that makes the routes cheap.

1. **Put the light routes behind a limiter and the read guard.** The service
   already has the machinery for `/v1/gossip` (`api/node.py:86-89`,
   `guard.take` + a dedicated `CapacityLimiter`). A separate limiter for
   `/v1/body/proof` and `/v1/transactions/{txid}` matches the reasoning already
   written down for gossip: one expensive family must not starve the rest.
2. **Index ids once, as blocks are applied.** The chain already knows every id at
   the moment it validates a block; recording `txid -> (height, index)` for
   coinbases and transactions and `proof_id -> (height, index)` for proofs turns
   both routes into a dict lookup plus one body reconstruction for the block that
   matched. Reorgs need the index to be maintained per branch -- the chain stores
   blocks by hash, so an index keyed by `(block_hash, id)` with a lookup over the
   adopted branch is simple and correct, or the index can be rebuilt from
   `main_chain()` whenever the tip changes (a much rarer event than a request).
3. **At minimum, hash lazily.** `body_proof` needs the full item list only for the
   block it matched, and comparing a candidate id to a digest does not require the
   list to be materialised before the match -- compare as you build, and only
   compute `body_root` for the one block that matched. That removes the
   per-request hashing of every block except the match, leaving the walk itself
   (cheap: reference copies) as the only O(height) cost.

**Tests to add.** A regression that pins the complexity rather than the answer:
build a chain of, say, 200 blocks with a handful of transactions each, then assert
that resolving a txid from the genesis block touches `_body_items` at most a
bounded number of times (monkeypatch it with a counter). That test fails today and
passes with option 2.

---

### L-04 (Low) — A `200` that is not JSON escapes the transport as `JSONDecodeError`

**Where.** `src/sccp/light/client.py:234-245`, `:121-130`, `:147-157`.

**What happens.** The HTTP transport promises one error type:

```python
# light/client.py:234-245
def _get_json(self, path: str, *, params: Mapping[str, str] | None = None) -> Mapping[str, object]:
    try:
        response = self._client.get(f"{self.base_url}{path}", params=params)
        response.raise_for_status()
    except httpx.HTTPError as exc:
        _fail(LightFailure.TRANSPORT, f"cannot fetch {path} from {self.base_url}: {exc}")
    document = response.json()
    if not isinstance(document, Mapping):
        _fail(LightFailure.TRANSPORT, f"{path} did not return a JSON object")
    return document
```

`raise_for_status()` inside the `try` turns "the node said 500" into a
`LightClientError`. `response.json()` on the next line is outside it, so "the node
said 200 and the body was HTML" -- a captive portal, a reverse proxy error page, a
router's login redirect, a node that has been replaced by something that is not
the node -- raises `json.JSONDecodeError`, a plain `ValueError`.

Where that lands depends on the route:

- **`/v1/state/proof/{key}` and `/v1/body/proof/{txid}`** are called straight from
  `LightClient.state` (`:149`) and `LightClient.transaction` (`:154`), with no
  intervening `try`. The exception escapes the client entirely.
- **`/v1/headers`** is called from `LightClient._page`, which catches
  `ValueError` (`:129`) and reports it as `LightFailure.TRANSPORT` with the
  message `"malformed header page: ..."`. Contained, but mislabelled: a transport
  failure is reported as a malformed *page*, which points a reader at the node's
  header encoding rather than at the connection.

The module documents the opposite contract -- `LightClientError` is what a caller
catches to distinguish "this node lied" from "this node is unreachable" and from
"the client is broken" -- and the light-client CLI verbs rely on that distinction
to exit with a status instead of a traceback.

**Impact.** Narrow: it needs a base URL that is not really serving the API. But
the failure mode is bad -- an unhandled `ValueError` from a function whose whole
purpose is to normalise failures -- and the fix is two lines. Worth fixing
precisely because the transport is the one place where "the other side is not
what we think it is" is the expected condition, not an exceptional one.

Note that `_page`'s catch is also load-bearing in a way it should not be: if the
`except ValueError` at `:129` were removed as "dead code" (it looks unreachable
after `HeaderPage.model_validate` raises `pydantic.ValidationError`, which *is* a
`ValueError`), the headers path would start leaking `JSONDecodeError` too. Once
the transport raises `LightClientError`, both paths can rely on the documented
type and `_page`'s catch can shrink to what it is for.

**Evidence.** `poc_light_json.py` and `poc_light_json_proofs.py` (Appendices A.6,
A.7) hand the real `HttpLightTransport` an `httpx.Client` stand-in that answers
every request with status `200`, `content-type: text/html` and
`<html><body>login required</body></html>`:

```
# poc_light_json.py -- the headers route
LightClientError (documented contract): transport - malformed header page: Expecting value: line 1 column 1 (char 0)

# poc_light_json_proofs.py -- the proof routes
state() raised JSONDecodeError: Expecting value: line 1 column 1 (char 0)
transaction() raised JSONDecodeError: Expecting value: line 1 column 1 (char 0)
```

The first line is the headers route (contained, mislabelled); the other two are
the proof routes (escaped). Neither script needs a socket: the substitute client
returns the same `httpx.Response` the transport would get from a captive portal.

**Remediation.** Move the parse inside the guarded region and translate both
failure modes:

```python
try:
    response = self._client.get(f"{self.base_url}{path}", params=params)
    response.raise_for_status()
    document = response.json()
except (httpx.HTTPError, ValueError) as exc:
    _fail(LightFailure.TRANSPORT, f"cannot fetch {path} from {self.base_url}: {exc}")
if not isinstance(document, Mapping):
    _fail(LightFailure.TRANSPORT, f"{path} did not return a JSON object")
return document
```

`ValueError` covers `json.JSONDecodeError` and httpx's own decoding errors. With
that in place `_page` can be simplified to parse-then-validate, since
`LightClientError` is now the only transport failure that reaches it.

**Tests to add.** One test per route in `tests/unit/test_light.py` -- or a single
parametrised one over the three paths -- using a transport stub whose `headers`,
`state_proof` and `body_proof` raise `json.JSONDecodeError`, asserting the client
raises `LightClientError` with `LightFailure.TRANSPORT`. A second test over
`HttpLightTransport` with an `httpx.MockTransport` returning
`200 text/html` pins the actual line that is wrong today.

---

### I-05 (Info) — The protocol doc describes a future-timestamp check the light client does not make

**Where.** `docs/design/PROTOCOL.md:2038-2040` versus
`src/sccp/light/headers.py:213-222` and `src/sccp/chain/block.py:95,603`.

`PROTOCOL.md` lists what a light client verifies about each header:

```
- `epoch_of(height)` matches, the timestamp is above the median of the previous
  `median_time_span` and no further than `future_drift` ahead of the wall clock,
  and `wins_required`/`seal_bits` are the ones `next_difficulty` derives from the
  heights it already holds -- a retarget is replayed, not taken on faith;
```

The code checks the first half only:

```python
# light/headers.py:213-222
def _check_timestamp(self, header: BlockHeader) -> None:
    """``timestamp`` must be strictly after the median time past."""
    if not self._timestamps:
        return
    median = median_time_past(self._timestamps[-MTP_WINDOW:])
    if header.timestamp <= median:
        _fail(
            LightFailure.TIMESTAMP,
            f"timestamp {header.timestamp} is not after the median time past {median}",
        )
```

There is no wall-clock bound. `future_drift` and `median_time_span` are not
parameter names anywhere in `src/` (the node's bound is `MAX_FUTURE_SECONDS`,
`block.py:95`, applied at `:603`), and the window is the constant `MTP_WINDOW`,
not a parameter.

**Impact.** None today: `HeaderChain` never reads the wall clock, so a header
timestamped in the year 3000 is accepted and carried, and nothing downstream
depends on it -- the client's answers are proofs against a state root, not
statements about time. The impact is on the reader: the doc is the specification
this review checks the code against, and a check that exists only in the doc is
how the next reader concludes the client is safer than it is. Either add the bound
(cheap -- `LightClient` would need a clock, which is a real API change) or delete
the clause and name the constant the code actually uses.

---

### I-06 (Info) — `HeaderChain` keeps every header, forever

**Where.** `src/sccp/light/headers.py:97` (the list), `:296` (the append),
`:133-136` (`header_at`), `:68-74` (why the kept record is small).

`_headers` is append-only and `header_at(height)` indexes it directly, so every
header the client has verified is retained for the lifetime of the process --
that is what makes the retarget replay and any historical lookup possible without
refetching. `LightHeader` (`:67-89`) is documented at `:68-74` as the reduced
form that makes the retention affordable: integers and digests rather than parsed
pydantic models. At mainnet's 600 s target that is 144 headers/day, ~52,600/year;
with a `LightHeader` of a few hundred bytes, single-digit MB per year --
acceptable for a desktop client, and the reason the trade is worth stating for a
phone or a long-lived embedded client. A pruning story needs a checkpoint anyway
(a client that syncs from genesis on every start is unusable), so this is not a
defect; it is the measurement that a future pruning decision will need.

---

### I-07 (Info) — Two small dead branches in the header route

**Where.** `src/sccp/node/service.py:1641-1648`.

```python
main = self.chain.main_chain()
window = main[from_height : from_height + limit] if from_height > 0 else main[:limit]
```

`main[0 : 0 + limit]` is `main[:limit]`, so the conditional computes the same
slice twice. Harmless, but it reads as though `from_height == 0` needed
protection. The second is `genesis_hash` on `HeaderPage` (`:1645`): it is
recomputed and serialised on every page and never read by `LightClient`, which
verifies the height-0 header itself against its pinned hash. If a caller was meant
to check it, that caller does not exist yet; if not, dropping the field would make
the page smaller and the contract narrower.

---

### I-08 (Info) — `GET /v1/transactions/{txid}` documents the opposite of what it does

**Where.** `src/sccp/node/api/chain.py:150-159` versus
`src/sccp/node/service.py:1606-1615`.

```
"""Return one confirmed transaction by its 32-byte hex id.

The record includes the block that carries it and the canonical body, so
a wallet can reconcile its history against the chain. Unknown ids are a
``404``; a mempool-only transaction is not found here.
"""
```

The service looks in the mempool first and answers `in_mempool=True` when it is
there (`service.py:1608-1615`), and `TransactionRecord` (`node/models.py:460-468`)
has no body field at all -- the body comes from `/v1/body/proof/{txid}`. The two
sentences that are wrong are the ones a wallet developer would rely on: a poller
that trusts "not found here" will stop polling the route it should be polling, and
one that trusts "includes the canonical body" will look for a field that is not
in the schema. Compare `I-05` of the 2026-11-29 report -- same family, same
cheap fix: say what the code does.

---

## 4. Coverage, and areas that came back clean

### 4.1 What was exercised

| Area | How | Result |
| --- | --- | --- |
| Trie determinism | 5 random trials: a live `StateTree` mutated by `set`/`delete` in random order, compared with `StateTree.from_leaves` rebuilt from the final key set, roots compared | **Equal in every trial** (Appendix A.5). The root depends on the key set, not on edit history -- which is what `state_root` must mean for two nodes replaying the same blocks in the same order to agree, and for a node that restores from leaves. |
| Proof roundtrip | Every leaf of a 7-key tree proved and verified; absence proof for a missing key; the deepest path in the tree measured | **All verify**, presence and absence (Appendix A.4). `max(depth + nbits)` stayed at 5 for the deepest key, i.e. the verifier's indexing is comfortably inside 256 bits for real trees -- see M-02 for the part it is not inside. |
| Header validation order | Read `HeaderChain.add` end to end against `PROTOCOL.md:2030-2043` | Height/`prev_hash`, hash linkage, `epoch_of`, MTP, `wins_required`/`seal_bits` re-derivation, genesis pinning and `seal_valid` are all present and in the documented order. `chain_work` is recorded as declared and never used for ranking, matching `PROTOCOL.md:2045-2050`. The missing piece is I-05. |
| Difficulty schedule | Read `next_difficulty` and `_k_change_allowed` against `PROTOCOL.md:1406-1422` | The arithmetic (4/3 slow, 3/4 fast, `k` clamps, one change per epoch, one epoch of grace) matches the text; the boundary comparison uses the `retarget_interval - 1` steady-state trick and is tested. What is wrong is which window it is fed -- H-01. |
| Proof binding | `verify_state_proof` and `verify_body_proof` against `_trusted` | The root is bound to a header the client verified at the height the document claims, the key/txid is bound to the request, and the value is re-canonicalised before hashing. No way to have a proof accepted against a header other than the one that commits to its root was found. |
| Failure taxonomy | Every `_fail` call in `light/**` against `light/failures.py` | Each refusal carries its own documented reason -- `transport`, `network`, `genesis`, `version`, `height`, `link`, `epoch`, `timestamp`, `difficulty`, `seal`, `finality`, `incomplete`, `proof` -- and the call sites raise the reason their docstring names. The exception types leaked by M-02 and L-04 are the only escapes found. |
| Node route shapes | `node/api/light.py`, `node/api/chain.py` | The three light routes take no caller-supplied trust (no height/root overrides) and re-derive the root they serve; M-03 and I-07 are the costs of that, I-08 is a docstring. |

### 4.2 What was not reviewed

The bridge and contracts, the web wallet, `deploy/**`, the gossip *application*
path beyond confirming the 2026-11-29 findings are closed, the economics of bonds
and rewards, the chess engine and PGN replay, and anything requiring a network.
The `mempool`, `finality` and `storage` modules were read only where the light
client's routes call into them (`transaction`, `main_chain`, block records).

---

## 5. Reproducing

Every script below runs from the repository root against this commit's source
(`sys.path.insert(0, "src")`), with the project's virtualenv:

```bash
# baseline
.venv/bin/ruff check src tests
.venv/bin/mypy src
.venv/bin/python -m pytest -q

# H-01 -- mainnet retarget divergence
.venv/bin/python /tmp/poc_light_sync_mainnet.py
.venv/bin/python /tmp/poc_frozen_mainnet.py

# M-02 -- IndexError out of the trie verifier
.venv/bin/python /tmp/poc_trie_indexerror.py
.venv/bin/python /tmp/poc_deepest.py

# 4.1 -- trie root is edit-order independent
.venv/bin/python /tmp/poc_trie_order.py

# L-04 -- non-JSON 200 on the headers and proof routes
.venv/bin/python /tmp/poc_light_json.py
.venv/bin/python /tmp/poc_light_json_proofs.py
```

All seven scripts, with their exact output, are in Appendix A. They are
self-contained: no network, no fixtures, no repository files written. Two of them
(`poc_light_sync_mainnet.py`, `poc_light_json_proofs.py`) clear
`params.genesis_hash` so a synthetic height-0 header is accepted; that is stated in
each script and in the finding it supports.

Baseline at this commit, before and after the review (no source changes were
made):

```
$ .venv/bin/ruff check src tests
All checks passed!

$ .venv/bin/mypy src
Success: no issues found in 102 source files

$ .venv/bin/python -m pytest -q
<1748 progress marks, elided>
=============================== warnings summary ================================
.venv/lib/python3.13/site-packages/fastapi/testclient.py:1
  ... StarletteDeprecationWarning: Using `httpx` with `starlette.testclient` is deprecated ...
-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html
EXIT:0
```

This environment's pytest prints no count line even for a single file, so the 1748
is the number of progress marks, i.e. of tests that ran. The single warning is
third-party. Nothing in this report is caught by that suite.

---

## 6. Recommended order of work

| Order | Item | Why now |
| --- | --- | --- |
| 1 | **H-01** -- derive the timestamp retention from `params.retarget_interval`, and make a short retarget window a `StateError` | It is the only finding that changes what the chain *is*. Two small edits plus two tests; the longer it waits the more mainnet-shaped data exists to migrate. |
| 2 | **M-02** -- move the path-bounds guard above the `_bit` read (`>=`, not `>`), and tighten the wire model's `nbits` bounds | Fifteen minutes, removes an off-contract exception from a verifier that parses hostile input, and makes the two existing guards reachable. |
| 3 | **L-04** -- move `response.json()` inside the transport's `try` | Two lines, and it is the difference between "the node is unreachable" and a traceback for every caller. |
| 4 | **I-08, I-05, I-07** -- say what the code does | Free, and the docstring and the protocol text currently mislead exactly the developers they are written for. |
| 5 | **M-03** -- index the body ids, or hash lazily, and put both routes behind a limiter | Not urgent at current heights; urgent once a public node serves a wallet in a loop. The `_body_items` counter regression is worth writing now regardless, so the cost cannot grow unnoticed. |
| 6 | **I-06** -- decide the header-retention story | A design decision, not a defect: record it next to the checkpoint plan. |

Two things this review would like to see pinned by tests in the next window, both
of which would have caught H-01: a **per-network invariant test**
(`recent_timestamp_window(params) >= params.retarget_interval` for every shipped
network with retargeting on), and a **cross-implementation replay** (the node's
schedule and `HeaderChain` fed the same synthetic mainnet chain must agree at
every retarget height). The light client exists to disagree with a node that lies;
the cheapest way to keep it honest is to make it agree with an honest node in the
suite.

---

## Appendix A — Proof-of-concept scripts

Run from the repository root with `.venv/bin/python`. None of them touches the
network, a fixture or a repository file.

Every script here is written against `bbbf515`, the commit this report reviews, and
is kept verbatim as the evidence for its finding. On 0.55.0, which fixes them: A.1
and A.2 import `MAX_RECENT_TIMESTAMPS`, a constant that release deleted along with
the bug, so they now fail at import rather than at an assertion, and the scripts
that drove the unfixed paths -- A.1, A.2 and A.3's `IndexError` -- can no longer
reproduce one, because the fix is exactly what Appendix C maps. The tests named in
Appendix C are the maintained, runnable form of these scripts.

### A.1 `poc_light_sync_mainnet.py` — H-01, end to end

```python
"""Show the light client refusing an honest mainnet header at height 40.

The full node keeps MAX_RECENT_TIMESTAMPS (11) block timestamps; the light
client keeps max(MTP_WINDOW, retarget_interval) = 40 on mainnet.  next_difficulty
only retargets when it is handed a full retarget_interval-long window, so the two
sides disagree the first time a retarget would fire.
"""

import sys

sys.path.insert(0, "src")

from sccp.chain.block import block_hash
from sccp.chain.difficulty import Difficulty, next_difficulty
from sccp.chain.state import MAX_RECENT_TIMESTAMPS, ZERO_HASH
from sccp.config import MAINNET
from sccp.errors import LightClientError
from sccp.light.headers import HeaderChain
from sccp.protocol.models import BlockHeader

# genesis_hash is cleared only so the synthetic height-0 header is accepted; the
# retarget rule under test (retarget_interval=40) is untouched.
params = MAINNET.model_copy(update={"genesis_hash": None})
print("retarget_interval =", params.retarget_interval,
      "MAX_RECENT_TIMESTAMPS =", MAX_RECENT_TIMESTAMPS)

BASE = 1_700_000_000
STEP = 100  # far faster than target_block_seconds=600, so a real retarget fires


def header(height: int, prev: str, seal_bits: int, k: int) -> BlockHeader:
    return BlockHeader(
        version=1,
        network="mainnet",
        height=height,
        prev_hash=prev,
        merkle_root="00" * 32,
        state_root="00" * 32,
        roster_root="00" * 32,
        timestamp=BASE + height * STEP,
        epoch=height // params.epoch_length,
        beacon_hash="00" * 32,
        wins_required=k,
        seal_bits=seal_bits,
        seal_nonce=0,
        miner="m" * 37,
    )


chain = HeaderChain(params=params)
tip = chain.add(header(0, ZERO_HASH, 0, params.wins_required))
print("height 0 accepted, k=%d seal_bits=%d" % (tip.wins_required, tip.seal_bits))

for height in range(1, 41):
    # What a full node computes: it only ever holds 11 timestamps.
    full_window = [BASE + h * STEP for h in range(max(0, height - MAX_RECENT_TIMESTAMPS), height)]
    full = next_difficulty(
        params,
        Difficulty(chain.tip.wins_required, chain.tip.seal_bits),
        height=height,
        timestamps=full_window,
        last_k_change_height=chain._last_k_change_height,
    )
    honest = header(height, chain.tip.block_hash, full.seal_bits, full.wins_required)
    try:
        record = chain.add(honest)
    except LightClientError as exc:
        print(f"height {height}: light client REFUSED the full node's header -> "
              f"{exc.reason}: {exc}")
        light_window = chain._timestamps[-params.retarget_interval :]
        light = next_difficulty(
            params,
            Difficulty(chain.tip.wins_required, chain.tip.seal_bits),
            height=height,
            timestamps=light_window,
            last_k_change_height=chain._last_k_change_height,
        )
        print(f"  full node schedule (11 timestamps): k={full.wins_required} "
              f"seal_bits={full.seal_bits}")
        print(f"  light client schedule ({len(light_window)} timestamps): "
              f"k={light.wins_required} seal_bits={light.seal_bits}")
        print(f"  chain stopped at height {chain.height}")
        break
    tip = record
else:
    print("no divergence up to height 40")
```

Output:

```
retarget_interval = 40 MAX_RECENT_TIMESTAMPS = 11
height 0 accepted, k=3 seal_bits=0
height 40: light client REFUSED the full node's header -> difficulty: header declares k=3 seal_bits=0, the schedule says k=4 seal_bits=1
  full node schedule (11 timestamps): k=3 seal_bits=0
  light client schedule (40 timestamps): k=4 seal_bits=1
  chain stopped at height 39
```

### A.2 `poc_frozen_mainnet.py` — H-01, the two windows side by side

```python
"""Mainnet difficulty is frozen on the full node and retargets on a light client."""

import sys

sys.path.insert(0, "src")

from sccp.chain.difficulty import Difficulty, next_difficulty
from sccp.chain.state import MAX_RECENT_TIMESTAMPS
from sccp.config import MAINNET

BASE, STEP = 1_700_000_000, 100  # 6x too fast: a retarget *must* fire

current = Difficulty(MAINNET.wins_required, MAINNET.seal_bits)
frozen = []
for h in range(1, 201):
    window = [BASE + i * STEP for i in range(max(0, h - MAX_RECENT_TIMESTAMPS), h)]
    current = next_difficulty(MAINNET, current, height=h, timestamps=window,
                              last_k_change_height=None)
    if h % MAINNET.retarget_interval == 0:
        frozen.append((h, current.wins_required, current.seal_bits))
print("full node, %d timestamps retained:" % MAX_RECENT_TIMESTAMPS, frozen)

current = Difficulty(MAINNET.wins_required, MAINNET.seal_bits)
retargeted = []
for h in range(1, 201):
    keep = MAINNET.retarget_interval
    window = [BASE + i * STEP for i in range(max(0, h - keep), h)]
    current = next_difficulty(MAINNET, current, height=h, timestamps=window,
                              last_k_change_height=None)
    if h % MAINNET.retarget_interval == 0:
        retargeted.append((h, current.wins_required, current.seal_bits))
print("light client, %d timestamps retained:" % MAINNET.retarget_interval, retargeted)

print("\nNote: full-node window arithmetic is exactly what state.py:1103 of")
print("block.py does: [*work.timestamps, header.timestamp][-MAX_RECENT_TIMESTAMPS:]")
```

Output:

```
full node, 11 timestamps retained: [(40, 3, 16), (80, 3, 16), (120, 3, 16), (160, 3, 16), (200, 3, 16)]
light client, 40 timestamps retained: [(40, 4, 17), (80, 5, 18), (120, 6, 19), (160, 7, 20), (200, 8, 21)]

Note: full-node window arithmetic is exactly what state.py:1103 of
block.py does: [*work.timestamps, header.timestamp][-MAX_RECENT_TIMESTAMPS:]
```

### A.3 `poc_trie_indexerror.py` — M-02, both ways in

```python
import sys

sys.path.insert(0, "src")

from sccp.chain.state_tree import StateProof, StateTree, verify
from sccp.light.proofs import StateProofView, verify_state_proof

tree = StateTree().set("alice", b'{"balance":1}')
root = tree.root
print("root", root.hex())

# nbits <= PATH_BITS is accepted by the wire model, but the walk then indexes
# bit 256 of a 32-byte path.
forged = StateProof(steps=((256, b"\x00" * 32),))
try:
    verify(root, "alice", forged)
except Exception as exc:  # noqa: BLE001 - print the concrete type
    print("trie verify raised", type(exc).__name__, ":", exc)

document = StateProofView.model_validate(
    {
        "network": "devnet",
        "key": "alice",
        "height": 1,
        "block_hash": "00" * 32,
        "state_root": root.hex(),
        "steps": [{"nbits": 256, "sibling": "00" * 32}],
    }
)
try:
    verify_state_proof(document, state_root=root.hex())
except Exception as exc:  # noqa: BLE001
    print("wire path raised", type(exc).__name__, ":", exc)
```

Output:

```
root a1c373ccc481074463188669fb093ab2a5a0fe8a5bb1fac8fe838a08d0b86d65
trie verify raised IndexError : index out of range
wire path raised IndexError : index out of range
```

The first line is the root of a one-key tree; the other two are the same failure
through the trie API and through `StateProofView` + `verify_state_proof`, i.e.
through the exact path `LightClient.state()` takes.

### A.4 `poc_deepest.py` — proof roundtrip and the `nbits` boundary

```python
"""Check the deepest legitimate proof step and the nbits boundary."""

import sys

sys.path.insert(0, "src")

from sccp.chain.state_tree import StateProof, StateTree, verify

tree = StateTree().from_leaves({k: k.encode() for k in ["alice", "bob", "carol", "dave", "erin", "frank"]})
root = bytes.fromhex(tree.root_hex)

for key in ["alice", "bob", "carol", "dave", "erin", "frank", "zoe"]:
    proof = tree.prove(key)
    depth = 0
    deepest = 0
    for nbits, _sibling in proof.steps:
        deepest = max(deepest, depth + nbits)
        depth += nbits + 1
    value = verify(root, key, proof)
    print(
        f"{key:6s} steps={len(proof.steps):2d} final_depth={depth:3d} "
        f"max(depth+nbits)={deepest:3d} leaf={proof.leaf is not None} verify={value!r}"
    )

# Boundary probes: what the walk does just past the end of a 32-byte path.
for steps in [((255, b"\x00" * 32),), ((255, b"\x00" * 32), (0, b"\x00" * 32)), ((256, b"\x00" * 32),)]:
    try:
        verify(root, "alice", StateProof(steps=steps))
    except Exception as exc:  # noqa: BLE001 - print the concrete type
        print(f"steps={[s[0] for s in steps]} -> {type(exc).__name__}: {exc}")
```

Output:

```
alice  steps= 2 final_depth=  2 max(depth+nbits)=  1 leaf=True verify=b'alice'
bob    steps= 4 final_depth=  6 max(depth+nbits)=  5 leaf=True verify=b'bob'
carol  steps= 4 final_depth=  6 max(depth+nbits)=  5 leaf=True verify=b'carol'
dave   steps= 2 final_depth=  2 max(depth+nbits)=  1 leaf=True verify=b'dave'
erin   steps= 3 final_depth=  3 max(depth+nbits)=  2 leaf=True verify=b'erin'
frank  steps= 2 final_depth=  2 max(depth+nbits)=  1 leaf=True verify=b'frank'
zoe    steps= 3 final_depth=  3 max(depth+nbits)=  2 leaf=True verify=None
steps=[255] -> StateError: a state proof does not lead to the given root
steps=[255, 0] -> IndexError: index out of range
steps=[256] -> IndexError: index out of range
```

`zoe` verifies with value `None` -- that is a valid absence proof, the leaf being
a proof of non-membership. `max(depth + nbits) = 5` is the deepest read any
proof of a six-key tree makes: three orders of magnitude inside the 256-bit
boundary, which is why the suite never sees the out-of-range read.

### A.5 `poc_trie_order.py` — the root depends on the key set, not on history

```python
"""Does the trie root depend only on the final key set, or on the edit history?"""

import random
import sys

sys.path.insert(0, "src")

from sccp.chain.state_tree import StateTree, verify

random.seed(7)
keys = [f"acct-{index}" for index in range(40)]

for trial in range(5):
    tree = StateTree()
    live: dict[str, bytes] = {}
    for _ in range(400):
        key = random.choice(keys)
        if random.random() < 0.45:
            value = f"v{random.randrange(5)}".encode()
            tree = tree.set(key, value)
            live[key] = value
        else:
            tree = tree.delete(key)
            live.pop(key, None)
    rebuilt = StateTree.from_leaves(live)
    same = tree.root_hex == rebuilt.root_hex
    print(f"trial {trial}: live={len(live)} incremental={tree.root_hex[:16]} rebuilt={rebuilt.root_hex[:16]} same={same}")
    if not same:
        for key in live:
            incremental = verify(bytes.fromhex(tree.root_hex), key, tree.prove(key))
            fresh = verify(bytes.fromhex(rebuilt.root_hex), key, rebuilt.prove(key))
            print(f"   proof mismatch for {key}: {incremental!r} vs {fresh!r}")
        break
```

Output:

```
trial 0: live=20 incremental=9213579c0c177d0a rebuilt=9213579c0c177d0a same=True
trial 1: live=20 incremental=fbc0a1cb990906c4 rebuilt=fbc0a1cb990906c4 same=True
trial 2: live=9 incremental=a6884ac9841b671b rebuilt=a6884ac9841b671b same=True
trial 3: live=20 incremental=cf5ddf677ca1596c rebuilt=cf5ddf677ca1596c same=True
trial 4: live=18 incremental=0a91b5665e742d1c rebuilt=0a91b5665e742d1c same=True
```

Five independent trials, each 400 random edits over a 40-key namespace (20%, 20%,
9%, 20% and 18% of the keys surviving), all agree. Edit history -- including
deletes, which are the operation most likely to leave a stale node behind -- does
not leak into the root, and a tree restored from leaves is indistinguishable from
one reached by replay.

### A.6 `poc_light_json.py` — L-04, the headers route (already contained)

```python
"""A node answering 200 with a non-JSON body raises ValueError, not LightClientError."""

import sys

sys.path.insert(0, "src")

import httpx

from sccp.config import DEVNET
from sccp.errors import LightClientError
from sccp.light import LightClient, HttpLightTransport


class Proxy:
    """An httpx.Client stand-in: 200 OK, HTML body (a captive portal or proxy)."""

    def get(self, url: str, params: object = None) -> httpx.Response:
        return httpx.Response(
            status_code=200,
            text="<html><body>login required</body></html>",
            headers={"content-type": "text/html"},
            request=httpx.Request("GET", url),
        )


transport = HttpLightTransport("http://127.0.0.1:8080", client=Proxy())  # type: ignore[arg-type]
client = LightClient(params=DEVNET, transport=transport)
try:
    client.sync()
except LightClientError as exc:
    print("LightClientError (documented contract):", exc.reason, "-", exc)
except Exception as exc:  # noqa: BLE001 - print the concrete type
    print("sync raised", type(exc).__name__, ":", exc)
```

Output:

```
LightClientError (documented contract): transport - malformed header page: Expecting value: line 1 column 1 (char 0)
```

This is the half of the transport that is right, and it is the model for the fix:
the headers route turns the decoder's `ValueError` into
`LightFailure.TRANSPORT`, as `light/client.py` promises.

### A.7 `poc_light_json_proofs.py` — L-04, the proof routes (escape)

```python
"""A non-JSON answer to the proof routes escapes LightClient as JSONDecodeError."""

import sys

sys.path.insert(0, "src")

import httpx

from sccp.config import DEVNET
from sccp.errors import LightClientError
from sccp.light import HeaderChain, HttpLightTransport, LightClient
from sccp.protocol.models import BlockHeader


class Proxy:
    """An httpx.Client stand-in that answers every route with a 200 and HTML."""

    def get(self, url: str, params: object = None) -> httpx.Response:
        return httpx.Response(
            status_code=200,
            text="<html><body>login required</body></html>",
            headers={"content-type": "text/html"},
            request=httpx.Request("GET", url),
        )


# genesis_hash is cleared only so the synthetic height-0 header below is taken;
# the route under test is the proof fetch, which never looks at the genesis.
params = DEVNET.model_copy(update={"genesis_hash": None})
transport = HttpLightTransport("http://127.0.0.1:8080", client=Proxy())  # type: ignore[arg-type]
client = LightClient(params=params, transport=transport)

genesis = BlockHeader(
    version=1,
    network=params.network_id,
    height=0,
    prev_hash="00" * 32,
    merkle_root="00" * 32,
    state_root="11" * 32,
    roster_root="00" * 32,
    timestamp=params.genesis_timestamp or 0,
    epoch=0,
    beacon_hash="00" * 32,
    wins_required=params.wins_required,
    seal_bits=0,
    seal_nonce=0,
    miner="m" * 37,
)
chain = HeaderChain(params=params)
chain.add(genesis)
client.chain = chain

for label, call in (
    ("state()", lambda: client.state("alice")),
    ("transaction()", lambda: client.transaction("ab" * 32)),
):
    try:
        call()
    except LightClientError as exc:
        print(f"{label} raised LightClientError, reason={exc.reason}: {exc}")
    except Exception as exc:  # noqa: BLE001 - print the concrete type
        print(f"{label} raised {type(exc).__name__}: {exc}")
```

Output:

```
state() raised JSONDecodeError: Expecting value: line 1 column 1 (char 0)
transaction() raised JSONDecodeError: Expecting value: line 1 column 1 (char 0)
```

Both proof routes escape the documented contract with the decoder's own exception,
which is the L-04 finding: the client is *synchronised* here (the header chain is
present and the tip is the genesis above), so the failure is purely the transport's
parse step running outside the `try` that exists for exactly this case.

## Appendix B — Files reviewed

| File | Read for |
| --- | --- |
| `src/sccp/config.py` | Every shipped network's `retarget_interval`, `wins_required`, `seal_bits`, `epoch_length`, `target_block_seconds`, `genesis_hash` (the H-01 table). |
| `src/sccp/chain/difficulty.py` | `next_difficulty` (`:135-138` the short-window no-op), `_k_change_allowed`, the 4/3 and 3/4 arithmetic, the `retarget_interval - 1` boundary comparison. |
| `src/sccp/chain/state.py` | `MAX_RECENT_TIMESTAMPS` (`:45`) and every use of it; whether the constant is a validation window or a consensus window. |
| `src/sccp/chain/block.py` | The retarget call site (`:1103`), the timestamp append/truncate, header validation order, MTP, `seal_bits`/`wins_required` re-derivation, `chain_work`. |
| `src/sccp/chain/state_tree.py` | `verify` (`:424-490`), the `_bit` helper (`:103-105`), the two path guards (`:441`, `:455`), `StateProof`/`StateProofStep` bounds, `from_leaves`, `prove`, `delete`. |
| `src/sccp/chain/chain.py` | Block storage, `main_chain()`, restoration paths, reorg handling (for M-03's index proposal). |
| `src/sccp/light/client.py` | `_get_json` (`:234-245`), `_page` (`:121-130`), `state()`/`transaction()` (`:147-157`), `sync()`. |
| `src/sccp/light/headers.py` | `HeaderChain.add` end to end, the timestamp window (`:298`), `epoch_of`, MTP, genesis pinning. |
| `src/sccp/light/proofs.py` | `verify_state_proof`, `verify_body_proof`, the `except (StateError, SerializationError)` at `:140-143`, `_trusted` binding. |
| `src/sccp/miner/block_builder.py` | The second retarget call site (`:271`) and the timestamps it hands `next_difficulty`. |
| `src/sccp/node/service.py` | The transaction and body-proof routes, `_body_items`, `body_root`, the `in_mempool` branch (`:1606-1615`). |
| `src/sccp/node/api/{light,node,chain}.py` | Route handlers, `_page` limits, the transaction docstring (`chain.py:150-159`), dead branches in the headers route. |
| `src/sccp/protocol/beacon.py` | `MTP_WINDOW` (`:54`) and its role in header validation. |
| `src/sccp/protocol/models.py` | `BlockHeader`, `StateProofView`/`StateProofStep`/`StateProofBranch`, `TransactionRecord` (`node/models.py:460-468`). |
| `docs/design/PROTOCOL.md` | `:1406-1422` (difficulty), `:2030-2043` (header validation order), `:2045-2050` (`chain_work`), `:2038-2040` (the `future_drift` claim), the light-client section. |
| `docs/audits/DEEPSEEK_AUDIT_11_29_26.md` | The findings this report re-checks or inherits. |
| `tests/unit/test_chain_difficulty.py`, `test_light.py`, `test_gossip.py`, `test_state_tree.py` (read-only) | Which networks the suite exercises -- the reason H-01 and M-02 are green. |

Nothing outside this list was changed. `ruff check src tests`, `mypy src` and the
full suite were run before and after; all three are unchanged and green (Section
5).

---

## Appendix C — Remediation (0.55.0)

Every finding above is fixed in 0.55.0 (`CHANGELOG.md` carries the user-facing
notes). This appendix maps each one to the change that answers it and the test
that pins it, so a later reader can check the fix rather than the intention.

| Finding | Change | Pinned by |
| --- | --- | --- |
| **H-01** | `chain/difficulty.py` gains `recent_timestamp_window(params)` = `max(MTP_WINDOW, retarget_interval)`; `chain/block.py:1103`, `miner/block_builder.py:271` and `light/headers.py:298` all truncate to it; `MAX_RECENT_TIMESTAMPS` is deleted; `next_difficulty` raises `StateError` at a retarget height whose window it cannot fill. | `tests/unit/test_chain_difficulty.py::test_a_retarget_without_its_window_is_an_error`, `::test_every_shipped_network_retains_a_full_retarget_window`, `::test_mainnet_retargets_on_the_window_it_now_retains`; `tests/unit/test_light.py::test_mainnet_retargets_and_a_light_client_replays_it` -- 201 synthetic mainnet headers through `HeaderChain.add`, five retargets, the cross-implementation replay this finding was raised from |
| **M-02** | `state_tree.verify` bounds `depth + nbits < PATH_BITS` before `_bit`, refuses a non-UTF-8 leaf key, and `light/proofs.py` bounds `StateProofStep.nbits` at `PATH_BITS - 1` and treats a stray `IndexError` as a rejected proof. | `tests/unit/test_state_tree.py::test_an_over_long_proof_step_is_refused_not_crashed`, `::test_a_leaf_key_that_is_not_utf8_is_refused`; `tests/unit/test_light.py::test_a_proof_step_that_leaves_no_bit_to_turn_on_is_refused` |
| **M-03** | `service._body_index` resolves the position item by item and `body_proof` builds one body per request (the matching block); `transaction()` compares ids the same way; the two proof reads spend a token from `NodeService.read_guard`, published on `/v1/policy` as `read_rate_per_second`/`read_burst`. | `tests/unit/test_api.py::test_a_body_proof_hashes_one_body_per_request` (counts `_body_items` calls), `::test_the_proof_routes_are_rate_limited_per_client` |
| **L-04** | `HttpLightTransport._get_json` reads `response.json()` inside its `try`; `LightClient._page` catches `ValidationError` only, so a transport's own failure is never relabelled a page parse. | `tests/unit/test_light.py::test_a_body_that_is_not_json_is_reported_by_the_transport`, `::test_a_page_that_is_not_a_header_page_is_the_transports_failure` |
| **I-05** | PROTOCOL.md 14.7 now states what the client checks and that it reads no clock; the node's `MAX_FUTURE_SECONDS` rule is named as the node's own. Documentation only -- no behaviour changed, because the code was right and the prose was wrong. | Reading; the code claim is the existing `light/headers.py::_check_timestamp`, exercised by `test_light.py::test_a_timestamp_the_median_time_past_forbids_is_refused` |
| **I-06** | Not a defect, not changed: `HeaderChain` still keeps every header. Section 14.7 explains why a client that forgot headers could neither replay a retarget nor answer `header_at`. | -- |
| **I-07** | The two dead branches in `service.headers` are gone (one slice expression now); `HeaderPage.genesis_hash` is kept and documented as informational, because it is already on the wire and removing a field would break the schema for no gain. | `tests/unit/test_light.py::test_a_light_client_syncs_a_live_node` (pages from 0 and from a mid height); the OpenAPI fixture covers the model |
| **I-08** | `TransactionRecord.body` is added and populated from the transaction's payload on both the mempool and the mined path; the route and service docstrings now describe what the route actually does. | `tests/unit/test_api.py::test_transaction_lifecycle_through_the_api`, `::test_a_confirmed_transaction_records_its_block_and_body` |

Decisions taken while fixing:

- **No migration path for an existing testnet.** Testnets are recreated with every
  release candidate, so the retarget fix needs no compatibility shim. On a mainnet
  it is a hard fork at height 40: until then a 0.54 and a 0.55 node agree block
  for block, and from there the 0.55 chain moves and the 0.54 one does not, so the
  upgrade has to be coordinated (CHANGELOG, Notes).
- **A short window raises rather than degrades.** Keeping the silent carry-over and
  merely retaining more samples would leave the same trap for the next caller that
  rebuilds a `State` by hand -- a snapshot, a test fixture, a future import.
- **The retention function lives next to the rule that reads it**, and `state.py`
  exports no window constant at all: the constant was the bug's shape, not just
  its value.
- **M-02 is bounded twice on purpose.** Tightening `StateProofStep.nbits` makes an
  over-long step a parse failure, but `StateProof` can be constructed without the
  wire model, so the verifier keeps its own bound. The regenerated
  `tests/fixtures/openapi.json` records the schema change, which is what its test
  exists to demand.
- **`WriteGuard` became `RequestGuard`** rather than gaining a second class: one
  token bucket, two instances (`guard`, `read_guard`), so a write flood and a
  proof flood cannot starve each other and the name no longer claims writes only.

Re-verified after the fixes: `ruff check` and `ruff format --check` clean over
`src`, `tests`, `scripts` and `deploy`; `mypy` clean in strict mode over
`src/sccp`; and the suite green -- 1759 tests collected under the default marker
filter (the 1748 of Section 5 plus the eleven named above) with exit code 0. The
web suite (`npm test`) is green at 245 tests, and `tsc --noEmit` is clean.

---

## Sign-off

This review covers `bbbf515` as described in the metadata table: the consensus
retarget path (`chain/difficulty.py`, `chain/block.py`, `chain/state.py`,
`miner/block_builder.py`), the light client (`light/*`), and the node routes that
feed both (`node/service.py`, `node/api/*`). It does not cover the consensus
engine internals, the KDF, the wallet origin, or the deployment configuration --
those were reviewed on 2026-11-29 and are listed in Section 2.

One finding blocks a mainnet genesis and nothing else does: **H-01**, because it
makes the *chain* inconsistent rather than merely one implementation; the light
client is only the messenger that reports it, and it reports it correctly against
the documented rule. **M-02** and **L-04** are contract violations that should be
fixed before any node or client is deployed outside a testnet, and both are
small. The five Info items are documentation and dead code. No finding in this
report affects value, authorization or the integrity of a proof -- the trie
arithmetic, the proof binding and the header-validation order all held up under
reading and under the PoCs in Appendix A.
