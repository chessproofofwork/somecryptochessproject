# Code review — 2026-12-08 (whole-tree pass: the node, the miner, the light client, the bridge)

| | |
| --- | --- |
| **Reviewer** | Cline (AI-assisted review), steered and spot-checked by the project owner |
| **Date** | 2026-12-08 |
| **Target** | commit `cee6744` (branch `audit-12-7-26`), version `0.73.0` |
| **Scope** | The whole Python tree (`src/sccp`, 45,513 lines over 111 modules) with the depth ordered by blast radius: `chain/` (consensus), `protocol/verification.py`, `miner/block_builder.py` and `miner/matchmaker.py`, `node/` (service, app, p2p, faucet, abuse), `light/` (headers), `wallet/`, `bridge/`, plus `contracts/EthHtlc.sol`, `tests/architecture/`, `pyproject.toml` and `.github/workflows/ci.yml` |
| **Out of scope** | The *level* of the economic parameters (subsidy, fees, slice shares are checked for accounting correctness, not for being the right numbers), chess-engine move quality, `src/web/**` beyond its build job, and `deploy/**` |
| **Method** | Line-by-line reading of every consensus-critical function and its mirror on the producer side; the CI gates read as the quality contract they are and then re-run locally; coverage measured rather than assumed; one executable reproduction of the concurrency finding (`docs/audits/probes/lock_hold_poc.py`, Appendix A.2); cross-checks of the Solidity contract's timelocks against `bridge/orders.py` and of the difficulty window between `chain/block.py:1251` and `light/headers.py:315` |
| **Baseline** | `ruff check src tests` → **all checks passed**; `ruff format --check` → **241 files already formatted**; `mypy` (strict, `src/sccp`) → **no issues in 111 source files**; `pytest -q` → **1,909 tests, 0 failures, 0 errors, 0 skips**; coverage → **86%** statements+branches (`chain/` package 77–97% by module, see Appendix B) |
| **Status** | Findings only. Nothing was edited; each finding names the file and line it lives on, what breaks, and the smallest change that fixes it. |

This is the fifth pass in the series and the first one that is a *code* review of the
whole tree rather than a security audit of one rewrite (the security passes are
`DEEPSEEK_AUDIT_{11_28,11_29,12_03,12_06,12_08}_26.md`; the previous code review was
`CODE_REVIEW_12_3_26.md`, which covered the light client, the state tree and the
mainnet schedule). The security questions have been asked and re-asked; the ones a
reviewer can still add are structural: *does the producer apply the same rule as the
validator*, *what does the lock cover*, *which tests are silent*, *what does the
budget ratchet actually ratchet*.

## 1. Summary

The code is in unusually good shape for a pre-genesis blockchain. The consensus
layer is a set of pure functions over an immutable-ish `State`; the validator
(`chain.block.connect_block`) and the producer (`BlockBuilder.build`) exist as an
explicit pair;
the docstrings state invariants and cite the audit IDs that produced them; CI runs a
three-version Python matrix, strict mypy, ruff, a coverage gate, a separate
adversarial suite, a separate explorator/web job and a separate Foundry job. Nothing
in this review argues for a redesign.

What it does argue for is a short list of **structural seams that are one commit away
from becoming consensus bugs**, and **two gates that quietly do not cover what a
reader assumes they cover**:

1. **The coinbase pricing rule exists twice** (`chain/block.py` and
   `miner/block_builder.py`), and the two copies are already *not* identical: the
   builder's work view primes two of the four fields the validator primes (`height`,
   `timestamps`; not `tip_hash`, not `proof_counts`). Nothing reads the two it omits
   inside `apply_block_body` today, so the chain is correct today — the divergence is
   latent, not live (**C-01**, **C-02**).
2. **Expensive proof replay runs while the node-wide write lock is held.** A
   `POST /v1/proofs` costs the caller one signature; it costs the node a full chess
   replay inside `write_lock`, which is the same lock `ingest_block` needs. Measured:
   a 1.5 s admission delays block ingest by 1.45 s (**S-01**, reproduced).
3. **The coverage gate passes at 86% while the consensus core sits below it**:
   `chain/finality.py` 77%, `chain/timeout.py` 77%, `chain/genesis.py` 78%,
   `chain/block.py` 83%, and `protocol/verification.py` — the function that decides
   whether a game counts as a win — at 81% with 39 partially covered branches
   (**T-01**).
4. **`tests/` is not type-checked.** `mypy` is strict over `src/sccp` only; the
   45,600 lines of test code that pin consensus behaviour are untyped, which is the
   code most likely to rot silently after a refactor (**T-02**).
5. **The file-size ratchet covers three files.** `tests/architecture/test_size_budgets.py`
   pins `node/service.py`, `node/run.py` and `chain/state.py`; the other five
   1,300+ line modules — `chain/tx.py` (1,821), `miner/engine_miner.py` (1,708),
   `miner/matchmaker.py` (1,672), `chain/block.py` (1,373), `wallet/service.py`
   (1,326) — are unbudgeted (**P-01**).

None of the five is an unmitigated exploit — **S-01** is live and measured, but
`RequestGuard`, `PROOF_CONCURRENCY` and the per-route body caps bound it, which is why
it is Medium. The first and fifth are what makes a *future* one likely, which is the
class of finding a pre-genesis review is actually for.


## 2. What the baseline actually says

A review that does not re-run the gates is just an opinion, so this one re-ran them.
All numbers below are from this working tree at `cee6744`.

| Gate | Command | Result |
| --- | --- | --- |
| Lint | `ruff check src tests` | clean (select: `E,F,W,I,UP,B,SIM,RUF,C90`) |
| Format | `ruff format --check src tests` | 241 files already formatted |
| Types | `mypy` (strict, `files = ["src/sccp"]`) | no issues in 111 source files |
| Tests | `pytest -q` | 1,909 passed, 0 failed, 0 error, 0 skipped |
| Coverage | `coverage run -m pytest` | 86% (19,331 statements, 6,278 branches) |
| Web | `npm ci && npm run typecheck && npm test && npm run build` | own CI job, Node 22/24 |
| Contracts | `forge test` | own CI job (`contracts/`) |

Two properties of that table are worth more than the numbers:

* **The defaults deselect the expensive suites, and CI re-selects the two that exist.**
  The `engine`, `adversarial`, `slow`, `network` and `container` markers are deselected
  by default (`pyproject.toml:103,109-115`) — so a developer's `pytest` is fast — and
  `.github/workflows/ci.yml` then runs `pytest -m adversarial` on every PR (`:51`) and
  the Stockfish smoke job nightly (`:123-150`). That is the right split: the default
  run is a fast signal, and the slow signal is not optional. The exceptions are the
  three markers CI never selects: `slow` and `network` have no tests at all, and
  `container` has four that nothing runs — see **Y-01**.
* **The coverage gate is layered.** `--cov-fail-under=85` over the whole package, plus
  a second job at `--cov-fail-under=95` over `sccp.crypto` and `sccp.serialization`.
  The layering is the right idea and, per **T-01**, pointed at the wrong second
  target: the modules whose correctness is *consensus* rather than *cryptography*
  are the ones the 85% line lets through.

## 3. Status of the earlier findings

Re-checked against the code, not against the previous report:

| Finding | Where the rule now lives | Status |
| --- | --- | --- |
| **H-03** (12-08): the two seats of a match could witness its flag receipt | `protocol/clocks.py:873-875` — `independent_witness_keys` filters both seats once, inside `verify_clock_evidence`, with the comment "the filter is applied once here so no caller can forget it"; `chain/block.py:459-463` additionally pays only `State.active_witnesses(epoch)` | **Fixed**, and the fix is at the right layer (a single filter inside the verifier, not a rule each caller re-applies) |
| **H-04** (12-08): a sponsored newcomer could name any fee and drain the reserve | `chain/tx.py:288-296` — `_onboarding_sponsored` returns False unless `tx.fee <= params.min_fee`; `apply_transaction` only skips the sender-balance check for a tx that passed it (`tx.py:1705-1711`) | **Fixed** |
| **H-05** (12-08): the finality weight floor gave every free identity a vote | `chain/finality.py:145-151` — the floor is `0` on testnet (`config.py:876`) and mainnet (`config.py:930`), so weight is settled wins; `threshold_reached` refuses a zero total (`finality.py:157-158`) | **Fixed by parameter**, see **C-04** — the field *default* is still `1` |
| **H-06** (12-08): a seat bought inside an epoch could be reimbursed for the block it forged | `State.active_witnesses` age rule, applied at `chain/block.py:459` | **Fixed** |
| **H-01** (12-03): mainnet never retargeted while the light client did | one window function, `difficulty.recent_timestamp_window`, used by both consensus writers of `State.timestamps` (`chain/block.py:1253`, `miner/block_builder.py:386-388`), by the snapshot format (`chain/state.py:1668`), and by the light client (`light/headers.py:316-319`) | **Fixed**; the light client's retarget inputs now match the node's field for field, including the `None`-vs-`0` equivalence of `last_k_change_height` (checked: `_k_change_allowed` returns True for `None` and computes `height - 0 >= epoch_length` for `0`, and the smallest positive retarget height *is* `epoch_length`, so the two agree everywhere a retarget can happen) |
| **I-05** (12-03): the protocol doc describes a future-timestamp check the light client does not make | still absent — `light/headers.py` has no ceiling | **Open**, deliberately (**C-05**) |

## 4. Findings

Severity here means "how bad is the *next* commit that touches this", not "how bad
is today". Every finding that is a live defect is labelled as such; the rest are
latent defects with a named trigger.

### 4.1 Correctness

#### C-01 (Medium) — The coinbase rule is written twice, and the two copies are already different

The reward arithmetic that decides what a block's coinbase pays exists verbatim in
two places:

* validator — `chain/block.py:1260-1309`, inside `connect_block`;
* producer — `miner/block_builder.py:284-323`, inside `BlockBuilder.build`.

Both compute `subsidy = minted_subsidy(...)`, `payouts = witness_forfeit_payouts(...)`,
`reserve_share = fees * onboarding_rebate_bps // 10_000`, `burn_share = fees *
fee_burn_bps // 10_000`, and
`value = subsidy - witness_slice + fees - reserve_share - burn_share`, then credit
the reserve, the burn counter and the variant rewards. The comments in the builder
say "mirroring ``connect_block``" and "Mirror ``connect_block``" — the author knew,
and the mirror is correct today (the builder even runs the *real*
`apply_block_body`, which is what keeps the two in step for the body).

They are not in the same order, though. The validator computes `rewards` **after**
crediting the coinbase (`block.py:1301-1309`); the builder computes it **before**
(`block_builder.py:285-291`), because it needs the reward map to build the coinbase
transaction. That is safe only because nothing between the two points touches
`work.minted_assets`, which `minted_variant_rewards` reads. A future rule that
mints an asset during coinbase settlement (a token-denominated block reward, say)
would silently give the miner and the validator different `state_root`s — the miner
would build blocks its own node rejects, which is the mining-halt failure mode of
audit H-02 arriving by a different road.

**Recommendation.** Extract one function in `chain/block.py`:

```python
def settle_block_rewards(
    work: State, params: NetworkParams, header: BlockHeader,
    proofs: Sequence[WinProof], fees: int,
) -> tuple[int, dict[str, int]]:
    """Credit the coinbase value, the witness slice, the reserve, the burn and the
    variant rewards; return the value the coinbase must pay and the reward map."""
```

The validator compares its return value against `coinbase.payload["amount"]`; the
builder passes it to `make_coinbase`. ~40 duplicated lines become 0, the ordering
question disappears (there is one order), and the tests that already pin coinbase
values (`tests/unit/test_block_*.py`) keep pinning it. Effort: an hour, mechanical.


#### C-02 (Medium) — The builder's "state the validator will see" omits two of the four fields the validator sets

`connect_block` primes the scratch state with four fields before applying the body
(`chain/block.py:1251-1256`):

```python
work.height = header.height
work.tip_hash = hash_hex
work.timestamps = [*work.timestamps, header.timestamp][-recent_timestamp_window(params):]
work.proof_counts = [*work.proof_counts, header.proofs_settled][-recent_timestamp_window(params):]
```

The builder's copy (`miner/block_builder.py:384-388`) sets two of them:

```python
work = self.chain.state.copy()
work.height = header.height
work.timestamps = [*work.timestamps, header.timestamp][-recent_timestamp_window(self.params):]
```

`tip_hash` is fine to omit — it is not a committed leaf (`chain/state.py:1230-1253`
roots accounts, pools, htlc, swap commits, tokens and the finality record only), so
it cannot change the root. `proof_counts` is fine to omit *today*, and this is worth
following carefully because both sides do use it: its only reader is
`difficulty._proof_starved` (via `next_difficulty`), and both the builder
(`miner/block_builder.py:110-117`) and the validator (`chain/block.py:702-713`) feed
it the **parent's** list, exactly as they both feed `parent.timestamps`. Grep
confirms `apply_block_body` and everything it calls never touch `proof_counts`, so
what `work.proof_counts` holds during the body is read by nobody.

So both omissions are correct, for two different reasons, neither of which is written
down at the builder. The next rule that reads either field inside the body path — a
per-window proof cap, a tip-relative rule — makes the builder produce blocks the
network refuses.

**Recommendation.** Same seam as **C-01**: a `_work_view(state, header, hash_hex)`
helper in `chain/block.py` that sets all four, called by both. Then "the builder runs
the validator's own function on the validator's own view" is true by construction
rather than by review.

#### C-03 (Medium) — `connect_block` depends on a field-ordering invariant nothing states

Reading `chain/block.py:1199-1257` in order:

1. `_check_header_shape` / `_check_timestamp` / `_check_difficulty` run against
   `parent_state` — correct, and the difficulty one *must* see the parent's window.
2. `work = parent_state.copy()`.
3. On an epoch boundary, `work.open_epoch(header.epoch, ..., height=header.height)`
   runs — it takes `height` as a parameter precisely because `work.height` is still
   the parent's.
4. `_check_body(work, params, block)` runs — with `work.height` still the parent's.
5. Only then are `work.height`/`tip_hash`/`timestamps`/`proof_counts` advanced.
6. Finally `apply_block_body` and the reward settlement run.

That is correct, and it is load-bearing: `_check_body` inspects the coinbase, the
merkle root, duplicate ids and the proof count — none of which read `work.height`, so
step 4 before step 5 is safe. But `State.matchable()` and the epoch helpers *do* read
`state.height`, so moving one line (advancing `work.height` before `_check_body`, a
change a well-meaning tidy-up makes) changes what the body is checked against.
Nothing in the function says which fields are parent-scoped and which are
child-scoped.

**Recommendation.** A comment block at `work = parent_state.copy()` naming the two
scopes ("everything above this line is parent-scoped; these four fields become
child-scoped only at line X, and nothing before that line may read them"), or the
`_work_view` helper of **C-02** where the transition is one call. Effort: minutes;
the value is entirely in the next reader.


#### C-04 (Low) — `finality_min_weight` defaults to the value audit H-05 removed

`config.py:589`:

```python
finality_min_weight: int = Field(default=1, ge=0)
```

while `TESTNET` (`config.py:876`) and `MAINNET` (`config.py:930`) both pass `0`, and
`DEVNET` (`config.py:963`) keeps `1` so its pinned fixtures stay byte-identical. The
field's own docstring explains exactly why `1` is the hole H-05 closed — every
zero-win seat carries a vote, and 60 zero-win seats outvote 3 miners with 10 wins —
and then leaves `1` as the default.

The invariant "public networks run a floor of 0" is therefore enforced by two literal
overrides in the same file and by nothing else. A fourth network, a
`NetworkParams.model_validate({...})` in a script, or a `model_copy` rebuilt from
defaults reintroduces a 2/3 quorum of free identities, and the shipped-network tests
would all still pass.

**Recommendation.** `default=0`, leaving devnet's explicit `1` in place (it is
already explicit, with a comment). Optionally a `model_validator` that refuses
`finality_min_weight > 0` when `network_id in {"mainnet", "testnet"}`. Effort: one
line.

#### C-05 (Low, by design) — The light client has no upper bound on a header timestamp

`light/headers.py` checks the median-time-past rule and the retarget schedule but
never compares a header's timestamp to wall clock, because it has no clock and no
trusted `now` (this is **I-05** from `CODE_REVIEW_12_3_26.md`, still open). The
consequence is bounded but real: a server that feeds the client headers with
timestamps years in the future passes the client's own MTP check, poisons its
`_timestamps` window, and then the *honest* chain's retarget at the next interval
computes a different `seal_bits`/`k` than the client's window implies — so the client
rejects the real chain until its window rolls over (`recent_timestamp_window`
entries: 40 blocks on mainnet).

On mainnet that is a liveness nuisance against a hostile server; the client can
re-sync from an honest one. On testnet/devnet, where `seal_bits = 0`
(`config.py:853`, inherited by devnet through `**TESTNET.model_dump()` at
`config.py:946`), it is not even that: a hostile server can fabricate a whole chain
from genesis with any bodies it likes, and a headers-only client has no defence
beyond the genesis pin. That is inherent to a headers client and is stated in the
module docstring ("fork choice is the job of the node it reads from"), but it means a
wallet pointed at an untrusted testnet node has testnet-grade security only.

**Recommendation.** Either (a) state the operational rule where operators will read
it — *point light clients at a node you trust; on a `seal_bits = 0` network they are
that node's readers* — in `docs/design/PROTOCOL.md` next to the light-client section
and in the `HeaderChain` docstring, or (b) give `HeaderChain.add` an optional
`now: int | None = None` and apply the node's `MAX_FUTURE_SECONDS` slack when the
caller supplies a clock. (b) is ~10 lines and a test; (a) is free. The habit exists
already: `tests/unit/test_light.py:200-204` pins that a header *version* from the
future is refused.

#### C-06 (Info) — things that look like bugs and are not

Recorded so the next reviewer does not re-derive them:

* **The coinbase can never be negative.** `onboarding_rebate_bps + fee_burn_bps >
  10_000` is refused at config load (`config.py:757-761`), `witness_time_forfeit_
  share_bps ≤ 10_000`, and `witness_forfeit_payouts` returns `{}` for `subsidy <= 0`,
  so `subsidy - witness_slice + fees - reserve - burn ≥ 0` always.
* **`assert` statements do not fire under `-O`, and nothing runs with `-O`.**
  `Dockerfile`, `docker-compose.yml`, the CI workflows and the shipped console
  script all run plain `python`. The 35 `assert`s in `src/sccp` are invariants and
  type narrowings, not validation (see **Y-02** for the convention that *is* worth
  pinning).
* **The retarget window cannot be short.** `recent_timestamp_window` is
  `max(MTP_WINDOW, retarget_interval)` and is the single writer of the window for the
  ledger, the snapshot and the light client, so a retarget always has its
  `retarget_interval` samples — and if it somehow does not, `next_difficulty` raises
  rather than silently carrying the parent's difficulty forward
  (`chain/difficulty.py:170-177`), which is the H-01 lesson encoded.
* **`earned_block_work` cannot be gamed by a proofless branch.** The chess term is
  credited only when the block carries `wins_required` proofs
  (`chain/difficulty.py:81-96`), so a heartbeat branch earns seal work alone.


### 4.2 Security and denial of service

#### S-01 (Medium, live) — Expensive proof replay runs inside the node-wide write lock

`NodeService.announce_proof` takes the global lock *before* handing the proof to the
mempool (`node/service.py:1812-1820`):

```python
def announce_proof(self, proof: WinProof) -> ProofAccepted:
    if proof.network != self.params.network_id:
        raise ProtocolError(...)
    with self.write_lock:
        proof_id = self.mempool.add_proof(proof)
    return ProofAccepted(network=self.params.network_id, proof_id=proof_id)
```

and `Mempool.add_proof` is where the chess replay happens — its own docstring says so
("Expensive chess replay therefore happens at admission, not at build",
`chain/mempool.py:356-383`, which calls `self._check_proof(proof, self.projection)`
and from there the block's proof checklist and `verify_win_proof`).

`write_lock` is the same lock `ingest_block` (`service.py:1835`), `submit_transaction`
(`1795`), `faucet_request` (`1803`), `add_transcript` (`1818`) and the epoch/finality
writers all take — and two *readers* take it too (`_cached_transcript` at `1770`,
`_transcript_for_game` at `1780`, which copies the dict before scanning it). So one
proof being replayed holds off every other write in the process **and** the transcript
reads a relay's follower is polling, including block ingest from a peer.

Measured (**Appendix A.3**, using the real `NodeService` from
`tests/support.open_test_node`, with the replay stood in for by a 1.5 s sleep):

```
ingest_block raised AttributeError after 1.45s
write lock held for ~1.50s by the proof path
proof rejected after the replay
control: ingest_block returned in 0.000s with the lock free
```

Scale that sleep to a real replay and the shape of the attack is clear: a 256 KiB PGN
takes hundreds of milliseconds of CPU to verify, and while it does, a peer's block sits
in `ingest_block` waiting for a lock held by client work.

What bounds the attack today, and why this is Medium rather than High:

* `RequestGuard` (`node/abuse.py:115-161`) is a per-client token bucket on the write
  routes, so a *single* IP cannot submit proofs without limit;
* `PROOF_CONCURRENCY = 2` (`node/app.py:79`) caps how many replays run at once;
* `ROUTE_BODY_LIMITS["/v1/proofs"] = 384 KiB` (`node/app.py:52`) bounds each body
  before it is parsed.

None of those bound the *aggregate*: the guard is keyed on the client's socket address
(or the rightmost `X-Forwarded-For`, correctly handled at `abuse.py:94-112`), and
addresses on this chain are free, so N source addresses buy N buckets. With two
concurrent replays each costing seconds of CPU, a distributed flood keeps `write_lock`
almost continuously held.

**Recommendation.** Do the expensive part outside the lock:

1. verify the proof against an immutable snapshot of the projection
   (`state.copy()` — copy-on-write, so it is cheap) *without* the write lock;
2. take `write_lock`, re-check only the cheap conditions (`proof_id`/`game_hash`
   already present, pool not full, mempool TTL) and insert.

The window that opens is a proof valid against height *h* being inserted after a block
landed; that is already possible — proofs are validated against the projection, not
the tip — and the uniqueness re-check is what the lock must preserve. Effort: half a
day including a concurrency test, and it is the difference between "a proof flood is
rude" and "a proof flood stops block ingest".


#### S-02 (Medium) — The witness-coverage gate fails open when the node stops reporting

`Matchmaker._witness_coverage_ok_locked` (`miner/matchmaker.py:968-983`) refuses to
pair an epoch whose active witnesses cannot supply
`clock_witness_quorum + MATCH_SEATS` — both seats of a match are excluded from
witnessing it (audit H-03) — which is the right rule: below that count a stall is
unsettleable and the losing seat profits by stalling. But it returns `True` for
`None`:

```python
if not self.require_witnesses:
    return True
if self.witness_coverage is None:
    return True
return self.witness_coverage >= self.params.clock_witness_quorum + MATCH_SEATS
```

`witness_coverage` is set from the follower's poll of the node's status
(`set_witness_coverage`, `matchmaker.py:955-966`). If the node stops reporting a count
— an older node, a status payload that lost the field, a relay started before its
first poll — the gate opens and the relay pairs exactly the matches whose losses
cannot reach the chain. The docstring is honest ("``None`` ... is not the same as
coverage being zero") and `require_witnesses` is the operator switch, but the default
posture is fail-open for the unsafe case, with no log line to say it happened.

**Recommendation.** Treat unknown coverage as insufficient when `require_witnesses` is
on (fail closed), or keep the fail-open behaviour for pairing but make it loud: one
`logger.warning` per epoch, plus the state in the relay's `status` payload, so an
operator can tell "not pairing because coverage is unknown" from "not pairing because
the roster is empty". Effort: minutes.

#### S-03 (Low) — The faucet's key is public, and its limits are in memory

`chain/genesis.py:114-120` derives the faucet's keypair from a per-network seed
(`hybrid_keypair_from_seed(sha256(seed).digest())`); the docstring calls it "the
deterministic, **public** faucet keypair of a test network", and `genesis.py` is
importable by anyone. So the faucet's genesis balance is spendable by any reader of
this repository, and its rate limits (`node/faucet.py:91-112`) restrain honest clients
only.

That is fine for a testnet, and `Faucet.__post_init__` refuses to exist anywhere else
(`faucet.py:82-83`), which is the guard that matters. Two consequences worth writing
down:

* the in-memory `_address_last` / `_client_history` maps reset on restart, so a
  restarted node hands out grants it already gave;
* any future plan that gives testnet coins *value* (a tournament prize pool, a
  snapshot) is broken by construction, because the faucet's funds are anyone's.

**Recommendation.** Two sentences in that module's docstring; no code change.

#### S-04 (Info) — `EthHtlc.sol` came back clean

Read in full against `bridge/orders.py`. `contracts/EthHtlc.sol`:

* has no owner, proxy, admin or upgrade path (stated in its header, and true — the
  only ETH entry points are `lock()` and a `receive()` that does nothing but revert
  `NoEther()`, `EthHtlc.sol:140-142`, so stray ETH cannot be swept into a lock and
  made unattributable);
* is checks-effects-interactions throughout: `claimed = true` / `refunded = true` are
  written *before* the `call{value:}` (`EthHtlc.sol:110-116`, `126-132`), so a
  beneficiary with a reverting or re-entering fallback cannot double-spend;
* refuses a second `claim` **and** a second `refund` (`AlreadyClosed`,
  `EthHtlc.sol:106,122`) — the mistake this contract shape usually makes;
* gates `refund` on `msg.sender == depositor` and `block.timestamp >= timelock`, and
  `claim` on `block.timestamp < timelock` plus the preimage (`sha256`, not `keccak` —
  the same digest the SCCP side uses).

Two design notes, neither a defect:

1. **The hashlock is reusable.** One `(preimage, hashlock)` pair redeems any number of
   locks. That is correct for independently funded locks, but it means one leaked
   preimage links every order that used it, and the `Claimed` event publishes it
   permanently. If order privacy ever matters, derive a per-order hashlock
   (`sha256(preimage || order_id)`) — a both-sides change.
2. **Closed locks are never deleted.** `_locks[id]` keeps `claimed`/`refunded` rows
   forever. Storage is cheap on an L2 and unbounded on L1; deleting in the terminal
   branch refunds gas and loses nothing the events do not already carry.

The timelock constants were cross-checked against `bridge/orders.py`: the SCCP leg
expires strictly before the ETH leg, so a taker who claims on one side has time to
claim on the other. That ordering is what makes an HTLC bridge safe, and it holds.


### 4.3 Testing

#### T-01 (High, live) — The coverage gate passes while the consensus core sits below it

Overall coverage is 86%, one point above the CI bar
(`.github/workflows/ci.yml:48`, `--cov-fail-under=85`). Per module (Appendix B), the
consensus and protocol packages read:

| Module | Coverage | Partial branches | What it decides |
| --- | --- | --- | --- |
| `chain/finality.py` | **77%** | 19 | whether a checkpoint is final |
| `chain/timeout.py` | **77%** | 29 | whether a timeout claim settles |
| `chain/genesis.py` | **78%** | 69 | what the first state is |
| `chain/block.py` | **83%** | 55 | whether a block is valid at all |
| `chain/state.py` | 85% | 86 | the committed ledger |
| `chain/tx.py` | 87% | 57 | whether a transaction is valid |
| `chain/state_tree.py` | 89% | 20 | the commitment everything is checked against |
| `protocol/verification.py` | **81%** | 39 | whether a game counts as a win |
| `miner/engine_miner.py` | **79%** | 66 | the producer's whole loop |
| `miner/matchmaker.py` | **83%** | 75 | who plays whom, and when a match settles |

The last two rows matter as much as the first: **`miner/engine_miner.py` at 79% is the
producer half of C-01 and C-02** — the code that decides what a block contains is
less covered than `chain/block.py` which judges it. A test suite that is 79% deep on
the miner cannot notice the day the two halves disagree.

`protocol/verification.py:verify_win_proof` is the single most economically
load-bearing function in the tree — its verdict is what pays a block reward — and it
is the least-covered protocol module, with 39 branches taken one way only. Some of
that is legitimate (engine-error paths, `time_forfeit` variants a unit test cannot
reach without a replayed game), but "legitimate" is a claim someone has to make, and
right now nothing forces it to be made: the 85% aggregate hides all seven of the
modules in that table — 27 of the 75 measured modules sit below the bar — and 1,122
partially covered branches across the package.

The second coverage job shows the pattern the project already knows how to use:
`--cov=sccp.crypto --cov=sccp.serialization --cov-fail-under=95`
(`ci.yml:54`). The same shape belongs on the consensus core.

**Recommendation.** Add a third gate:

```yaml
- name: Coverage gate (consensus >= 92%)
  run: pytest -q --cov=sccp.chain --cov=sccp.protocol --cov-fail-under=92
```

That subset reads **87%** today (6,270 statements, 2,442 branches, 636 missed and 497
partial), so 92% means closing ~430 more decisions — bounded one-off work, and work
someone does *once* rather than re-argues every release. For the two modules a gate
cannot fix on its own, either close the gaps or add `# pragma: no cover` with the
reason (the project already uses that convention for "guarded by `__post_init__`"
branches, e.g. `miner/block_builder.py:94`). Do not lower the aggregate bar; raise the
floor under the part that matters.

#### T-02 (Medium, live) — `tests/` is not type-checked

`pyproject.toml`:

```toml
[tool.mypy]
python_version = "3.11"
files = ["src/sccp"]
strict = true
warn_unreachable = true
pretty = true
```

`ruff` covers `src tests scripts deploy` (`ci.yml:41-42`) but `mypy` covers `src/sccp`
only. That is 45,600 lines of test code — 129 modules, 98 of them in `tests/unit` —
outside strict typing, and it is more test code than there is `src` code (45,513
lines). The tests are where consensus behaviour is *pinned*; a signature change in
`State` or `connect_block` is caught in `src` and then re-asserted by untyped test
code whose failures are `AttributeError` at runtime rather than a type error at commit
time.

The realistic objection is that strict typing over test doubles is painful. That is
true, and `tests/support.py` (typed already) is the answer: type the helpers, keep the
per-file overrides small, and start with the suites that construct consensus objects —
`test_block_*`, `test_chain_*`, `test_state_*`, `test_light*`, `test_poc_*`.

**Recommendation.**

```toml
[[tool.mypy.overrides]]
module = "tests.*"
disallow_untyped_defs = false
```

plus `files = ["src/sccp", "tests"]`. Expect a few dozen errors on the first run; the
ones that are real are worth more than the noise.

#### T-03 (Low, live) — A helper is collected as a test and asserts nothing

`tests/unit/test_light.py:47` does `from support import test_params`, and because the
helper's name starts with `test_`, pytest collects it as a test in that module. It
returns a `NetworkParams` instead of asserting anything, so the run carries it as a
passing test plus this warning (verbatim from `pytest tests/unit/test_light.py`):

```
tests/unit/test_light.py::test_params
  .../_pytest/python.py:191: PytestReturnNotNoneWarning: Test functions should return
  None, but tests/unit/test_light.py::test_params returned <class 'sccp.config.NetworkParams'>.
  Did you mean to use `assert` instead of `return`?
```

Verified locally: `python -m pytest tests/unit/test_light.py::test_params -q` reports
`1 passed` while asserting nothing. Cute (the "test" is green by not existing) and
harmless — except it is a warning every contributor learns to ignore, which is how a
real warning gets ignored later.

**Recommendation.** `from support import test_params as light_params` (or rename the
helper to `one_ply_params`), and add
`filterwarnings = ["error::pytest.PytestReturnNotNoneWarning"]` to
`[tool.pytest.ini_options]` so the next one cannot land. Effort: minutes.

#### T-04 (Low) — The property-based suite is thin where the invariants are richest

`tests/property/` is 17 tests over 287 lines: crypto round-trips, PGN round-trips,
serialization round-trips and the swap auction. The three places where
hypothesis-style testing pays for itself most are absent:

* **`state_tree`**: root depends on the *set* of leaves, not the order they were
  written; a proof for a present key verifies and one for an absent key does not.
* **`fork choice`**: given two branches with known `earned_block_work`, the adopted
  one is a function of work then hash — a small generator over random branch shapes
  would pin the tie-break rule harder than any example test.
* **`difficulty`**: `next_difficulty` is a pure function of `(parent, height, window)`;
  a property that the same window always yields the same schedule, and that a slower
  window never raises `k`/`seal_bits`, is cheap and catches a whole class of retarget
  edit.

**Recommendation.** Four properties, one per bullet plus a round-trip. Effort: a day,
and it is the cheapest coverage in the tree — those functions are pure.


### 4.4 Structure, size and maintainability

#### P-01 (Medium, live) — The size ratchet guards three files; the five next-largest are unguarded

`tests/architecture/test_size_budgets.py:24-41` pins:

```python
FILE_BUDGETS = {
    "src/sccp/node/service.py": 2_330,   # actual 2,314
    "src/sccp/node/run.py": 320,         # actual   295
    "src/sccp/chain/state.py": 1_950,    # actual 1,947
}
```

— i.e. the ratchet works, and it works *because* those budgets are close: three lines
of headroom on `state.py` and sixteen on `service.py` means the next growth there has
to make its case. (The file's own docstring is candid that the numbers are "a
tripwire, not a target", which is the right calibration — a tight budget that nobody
can meet gets raised once and ignored forever.) The rest of the tree has no floor at
all:

| Module | Lines | Budgeted |
| --- | --- | --- |
| `node/service.py` | 2,314 | yes (2,330) |
| `chain/state.py` | 1,947 | yes (1,950) |
| `chain/tx.py` | 1,821 | **no** |
| `miner/engine_miner.py` | 1,708 | **no** |
| `miner/matchmaker.py` | 1,672 | **no** |
| `chain/block.py` | 1,373 | **no** |
| `wallet/service.py` | 1,326 | **no** |

`chain/tx.py` at 1,821 lines is the ledger's validation and the place every new
transaction kind lands. `miner/engine_miner.py` and `miner/matchmaker.py` together are
3,380 lines of protocol-critical coordination. None of them is budgeted, so none of
them has a reason to stop growing, and the test that would notice (`test_size_budgets`)
is looking at the three files that are already under control.

The budget file's own comment documents the intended extraction and whether it has
happened; that is good practice, and it is currently the only place the plan lives.

**Recommendation.** Add the five unbudgeted consensus/protocol modules at their
*current* size (a no-op ratchet — the point is not to shrink them today, it is to stop
them growing unnoticed). The `METHOD_BUDGETS` half of the file only knows about
`NodeService` and `State` (`test_size_budgets.py:43-46,73-84`), so a class-level
budget for `Mempool`, `Matchmaker` and `WalletService` is the same one-line addition.
Effort: minutes; the mechanism already exists.

#### P-02 (Low) — Block validation encodes every transaction three times

`chain/block.py:_check_body`:

```python
size = block_size(block)                     # :1050  canonical_json(model_dump()) of the WHOLE block
...
if header.merkle_root != merkle_root_of(block):   # :1058  -> txid() per tx
...
ids = [txid(block.coinbase), *(txid(tx) for tx in block.transactions)]   # :1061
```

`txid` is `domain_hex(Domain.TX, tx_body(tx))` (`chain/tx.py:175-177`), i.e. a
canonical encode plus a hash of one transaction; `block_size` is a canonical encode of
the whole block (`block.py:286-288`). So by the time a block is accepted its
transactions have been canonically encoded three times — once whole, once for the
merkle root, once for the duplicate-id scan — and `merkle_root_of` and the `ids` line
compute the *same* `txid`s twice, one line apart.

That is on the ingest path **S-01** shows is contended, and it scales with block size:
a 4,000-transaction block re-encodes megabytes of JSON to produce two identical
`txid` lists.

**Recommendation.** Compute the ids once and derive both answers from them:

```python
tx_ids = [txid(tx) for tx in ([block.coinbase] + block.transactions) if tx is not None]
if len(set(tx_ids)) != len(tx_ids):
    _fail(BlockFailure.DUPLICATE, "the block repeats a transaction id")
if header.merkle_root != body_root([*tx_ids, *(p.proof_id for p in block.proofs)]):
    _fail(BlockFailure.MERKLE, "merkle_root does not match the block body")
```

`merkle_root_of(block)` stays as the public helper (it is used by the builder and by
tests); `_check_body` just stops calling it. Same verdicts, one third of the encoding,
and the duplicate check becomes free. Effort: minutes.

#### P-03 (Low) — `verify_win_proof` is a 57-branch function against a stated bar of 20

`protocol/verification.py:136`:

```python
def verify_win_proof(proof: WinProof, context: ProofContext) -> VerifiedProof:  # noqa: C901  complexity 57
```

The bar is not invented here — `pyproject.toml:133-139` sets `max-complexity = 20` and
calls itself "a ratchet, not a target: 20 is the bar for new code. The functions that
were already above it carry a `# noqa: C901` with their score, so the debt is
visible." `verify_win_proof` is the largest such debt in the tree, by a factor of two
(`clocks.py` 36, `matchmaker.py` 30, `pgn.py` 28, `config.py` 27).

The body is already numbered 1–9 in comments, which is the tell: the numbers *are* the
function boundaries. Each stage — network/epoch binding, roster and key resolution,
digest and commitment, opening-book check, replay, result and clock agreement, payout
identity — returns a value or raises, so extraction is mechanical and
behaviour-preserving, and it makes the **T-01** coverage number meaningful per stage
rather than per function.

**Recommendation.** Nine `_verify_*` steps returning small dataclasses, with
`verify_win_proof` as the orchestrator. Keep the `# noqa` until the orchestrator drops
under the ceiling, then delete it. Effort: a day, best done *with* **T-01**'s
`chain`/`protocol` gate so the refactor is measurably safe.


### 4.5 Process, CI and conventions

#### Y-01 (Low) — One test surface is declared, gated and never run; two markers match nothing

`pyproject.toml:109-115` declares five markers, and `addopts` deselects all of them so
the default run is fast. What actually executes:

| Marker | Tests | Where it runs |
| --- | --- | --- |
| `adversarial` | 6 (`tests/adversarial/test_record_tampering.py`) | every PR — `ci.yml:51` |
| `engine` | 2 (`tests/integration/test_stockfish_smoke.py`) | nightly + manual only — `ci.yml:123-150` |
| `container` | 4 (`tests/e2e/test_container_smoke.py`) | **nowhere** |
| `slow` | 0 | — |
| `network` | 0 | — |

The `container` case is the one worth acting on. `tests/e2e/test_container_smoke.py`
is a real end-to-end test: it builds the image from the current tree, boots a devnet
node in it, mines past `coinbase_maturity` and asserts the subsidy and fee rewards
land (`MINER_PAYOUT_BLOCKS`, `tests/e2e/test_container_smoke.py:81`; the assertions
are `:1025-1026`). It is already gated twice (the marker at `:96-102` plus
`SCCP_RUN_CONTAINER_E2E=1`) so it cannot slow a normal run, and it is the only test
that exercises the shipped `Dockerfile` and `docker-compose.yml`. Nothing runs it, so
a Dockerfile change ships untested — and the test's own comment shows it has already
been invalidated once by a stale image tag.

The nightly `engine` job is the right shape (a binary fetch does not belong on a PR);
`slow` and `network` are markers with no members, which is worse than useless: they
imply coverage the suite does not have.

**Recommendation.** Add a scheduled `container` job — weekly is enough, next to the
nightly `engine` one:

```yaml
  container:
    if: github.event_name == 'schedule' || github.event_name == 'workflow_dispatch'
    steps: [...]
      - run: SCCP_RUN_CONTAINER_E2E=1 pytest -m container -q
```

and delete `slow` and `network` from `markers` until a test uses them.

#### Y-02 (Low) — The complexity ratchet's "score in the noqa" convention is enforced by nothing

`pyproject.toml:133-139` states the convention precisely: "The functions that were
already above it carry a `# noqa: C901` with their score, so the debt is visible at
the definition and cannot grow unnoticed." All 11 occurrences in `src` do carry it —
`# noqa: C901  complexity 57` and so on, and `RUF` is in `select`, so an *unused* noqa
is already a lint error.

What is not enforced is the number. A function at 20 can be edited to 45, the score in
the comment silently becomes a lie, and `ruff` says nothing because the `noqa` is
still doing its job. The "cannot grow unnoticed" claim depends on a human re-reading
the comment and comparing it to a count they do not have.

**Recommendation.** A ten-line architecture test in
`tests/architecture/` that parses each `# noqa: C901  complexity N`, recounts the
function's branches with `ast` (or shells out to `ruff check --select C901` with
per-function thresholds), and fails when the recorded score is below the real one.
Effort: an hour. It converts a comment into a ratchet, and this codebase clearly
believes in ratchets.

#### Y-03 (Info) — Audit filenames are ambiguous and the directory has no index

`docs/audits/` holds thirteen documents whose dates are `MM_D_YY`:
`CODE_REVIEW_12_3_26.md` and `CODE_REVIEW_12_8_26.md` sit next to
`DEEPSEEK_AUDIT_12_3_26.md`, and `11_28_26`, `11_29_26`, `11_30_26` are days *before*
`12_3_26`. String-sorting the directory therefore orders it correctly by accident
(zero-padded months), but a filename like `CODE_REVIEW_12_8_26.md` reads equally as
3 December and 12 August, and nothing in the tree resolves it — I had to read git
history to confirm which review this one follows.

There is also no index: `CODE_REVIEW_12_3_26.md`'s findings are referenced by ID
(H-01…H-06, I-05) from later documents, and the only way to find the document that
defines an ID is `grep`.

**Recommendation.** `docs/audits/README.md` with one table (date, author, kind,
findings it opened, which later audit closed them) and ISO dates (`2026-12-08`) in the
table even if the filenames stay. That is the artefact that makes a finding's status
auditable instead of remembered — and it is exactly what §3 of this document had to
reconstruct by hand.

#### Y-04 (Info) — What is already good, so nobody "fixes" it

Negative findings are worth as much as positive ones for a document like this:

* **CI separation is right.** `check` (3 Pythons), `web` (Node 22/24),
  `contracts` (`forge test`), `engine` (nightly Stockfish) are four jobs with
  different toolchains, `fail-fast: false` on both matrices, and `concurrency` with
  `cancel-in-progress` so a superseded push does not burn a runner. A Solidity or
  explorer regression cannot hide behind a green Python matrix.
* **`addopts` and CI do not double-run.** `addopts` carries `-m 'not engine and not
  adversarial ...'`, and `ci.yml:51` passes `-m adversarial` — the command-line `-m`
  wins, so the adversarial suite runs once, not twice, and the default job never
  silently includes it.
* **`ruff format --check` covers the same paths as `ruff check`** (`ci.yml:41-42`), so
  formatting is not a review-time argument. Baseline: 241 files formatted.
* **The `-O` question is moot.** Nothing runs with assertions disabled (`Dockerfile`,
  compose, workflows, console script), so the 35 `assert`s in `src/sccp` are the
  invariants they look like.


## 5. Prioritised recommendations

Ordered by (risk removed) / (effort). The first three are the ones I would take in the
next two commits; the rest are a backlog whose order is a suggestion.

| # | Change | Findings | Effort | Why now |
| --- | --- | --- | --- | --- |
| 1 | Move the chess replay out of `write_lock` in `announce_proof` | **S-01** | ½ day + test | The only finding with a measured, reproducible effect on block ingest. Everything else is latent. |
| 2 | Extract `settle_block_rewards` and `_work_view` in `chain/block.py`; call both from the builder | **C-01**, **C-02**, **C-03** | ½ day | Removes the class of bug that *is* this codebase's failure mode: producer and validator drifting apart. Three findings, one seam. |
| 3 | Add a `sccp.chain` + `sccp.protocol` coverage gate at 92%, and a `tests/` mypy override | **T-01**, **T-02** | ½ day | Makes 2 and 3 safe, and every subsequent consensus edit cheaper. Do it *before* the `verification.py` refactor, not after. |
| 4 | `finality_min_weight` default → `0`, plus the mainnet/testnet validator | **C-04** | 1 line | The H-05 hole is currently closed by two literal overrides in one file. |
| 5 | Budget the five unbudgeted modules at current size | **P-01** | minutes | Free. The mechanism already exists and is pointed at the wrong files. |
| 6 | Fail closed (or log loudly) on unknown witness coverage | **S-02** | minutes | The wrong default for the failure mode it exists to prevent. |
| 7 | One `txid` pass in `_check_body` | **P-02** | minutes | Free CPU on the ingest path S-01 contends for. |
| 8 | Split `verify_win_proof` into nine steps | **P-03** | 1 day | Highest-complexity function, lowest-coverage module, most valuable function. Do after #3. |
| 9 | Rename the `test_params` helper; make the warning an error | **T-03** | minutes | Hygiene, with a real benefit: warnings stay meaningful. |
| 10 | Add four properties (`state_tree`, fork choice, `difficulty`, round-trip) | **T-04** | 1 day | Cheapest coverage in the tree — the functions are pure. |
| 11 | Run the `container` e2e weekly; drop the dead `slow`/`network` markers | **Y-01** | 1 hour | The Dockerfile is shipped and currently untested. |
| 12 | Enforce the `# noqa: C901 complexity N` scores with a test | **Y-02** | 1 hour | Turns a comment into a ratchet. |
| 13 | `docs/audits/README.md` index with ISO dates | **Y-03** | 1 hour | Makes the next "is H-05 fixed?" a table read instead of an archaeology exercise. |
| 14 | Say out loud what a light client on a `seal_bits = 0` network trusts | **C-05** | 10 lines | The one place where the security model is weaker than a reader would guess. |

Four findings carry no row because the recommendation is "write it down" rather than
"change it": **S-03** (two sentences in the faucet docstring — the risk is for whoever
next gives testnet coins value, not for this release), **C-06** (checked, sound, and
worth re-checking only if the fee split changes), **S-04** (a clean read of
`EthHtlc.sol`, and its two notes are both-sides changes for a later date) and **Y-04**
(the things not to touch).

### What I would *not* change

* **The pure-function consensus design.** `connect_block(block, parent_state, params)
  -> ConnectedBlock` with no clock, no I/O and no globals is why this review could be
  done by reading, and why the PoC for S-01 was twenty lines. Keep it.
* **The docstring-as-specification habit.** `chain/mempool.py`, `chain/finality.py` and
  `node/abuse.py` state their invariants and the audit IDs that produced them. It is
  the single highest-leverage practice in the repository and it is why the "status of
  earlier findings" table could be filled in honestly.
* **The 85% aggregate coverage bar.** It is a reasonable floor for *breadth*. The
  finding is that it needs a second, narrower gate on top — not that it is too low.
* **The `State` copy-on-write model.** It is what makes "verify against a snapshot
  without the lock" (S-01's fix) cheap, and it is already load-bearing everywhere.

## 6. Method and limits

* **Read, not fuzzed.** Every consensus function was read line by line and its
  producer-side mirror read next to it. No differential fuzzing was run between
  `build_block` and `connect_block`; **C-01**/**C-02** are the argument for doing it.
  *(0.74.0 wrote it: `tests/property/test_builder_validator_properties.py` mines with
  the real builder and re-validates with the real `connect_block`, and asserts the
  fee split, the supply, the recipients' deltas, the state root and the windowed
  fields on generated bodies. It also reproduces this document's own reasoning about
  C-02 -- removing the builder's priming call leaves every property green, because a
  field no leaf commits and no body path reads is invisible from outside, which is
  exactly why that finding is latent rather than live.)*
* **One executable reproduction.** **S-01** was demonstrated with
  `docs/audits/probes/lock_hold_poc.py` (Appendix A.2) on the real `NodeService`. Its
  timings are wall clock on this machine and the replay is a sleep — the *claim* is
  about lock coverage, which the sleep preserves exactly; the *magnitude* depends on
  the PGN and the engine, which the PoC does not measure and does not claim to.
* **Coverage is measured with the default marker selection** (`pyproject.toml:103`), so
  the `engine`, `adversarial`, `container` and `slow` suites do not contribute. That
  understates the suites' depth and overstates the modules those markers reach; it is
  the same number CI gates on, which is why it is the right one to quote.
* **No benchmarks were run.** **P-02** is argued from the code (three encodings of the
  same data), not from a profile. If a profile contradicts it, believe the profile.
* **The economic parameters were checked for arithmetic, not for policy.** Whether
  `subsidy`, `onboarding_rebate_bps` and `fee_burn_bps` are the *right* numbers is out
  of scope by design; whether the four shares can exceed the fees they divide is not,
  and they cannot (C-06).
* **Nothing in the tree was edited.** All findings reference the code as it stands at
  `cee6744`; the only files this review wrote are this document and the PoC beside it
  (`docs/audits/probes/lock_hold_poc.py`).


## Appendix A — The S-01 reproduction

### A.1 What it does, and what it does not claim

`docs/audits/probes/lock_hold_poc.py` uses the real `NodeService` built by
`tests/support.open_test_node`, replaces `Mempool._check_proof` — at the *class*
level, because `Mempool` is a slotted class — with a stand-in that sleeps 1.5 s and
then refuses, submits a proof from a worker thread, and times
`service.ingest_block` from the main thread.

`_check_proof` is the expensive half of admission in **both** the reviewed code and
the fix (in 0.73.0 it ran inside the lock, from 0.74.0 it runs outside it), so one
probe measures either. The probe was originally written against `add_proof`, which
0.74.0 no longer routes through; switching to the inner step is what keeps the "did
the lock get held?" question answerable across the fix.

It does **not** claim:

* that 1.5 s is how long a real replay takes (that depends on the PGN and the engine);
* that a *valid* proof is needed (the replay is what is being timed, and the stand-in
  replaces it — an invalid proof spends the same wall clock);
* anything about a flooded or multi-client scenario (that argument is in S-01 and rests
  on `RequestGuard` being keyed per client).

It **does** claim: at `cee6744`, `ingest_block` could not proceed while a proof
admission was in progress, and the delay equalled the admission time. That is the
whole finding.

### A.2 Source

The listing replaces the module docstring with its first line; from
`from __future__ import annotations` to the end it is the file on disk verbatim
(`docs/audits/probes/lock_hold_poc.py`). It is the 0.74.0 file: A.3 records the one
change to it, the stand-in moving from `add_proof` to `_check_proof` so that the
same probe answers for both versions.

```python
S-01 probe: does an expensive proof admission hold the node-wide write lock?

from __future__ import annotations

import contextlib
import sys
import threading
import time
from types import SimpleNamespace

sys.path.insert(0, "tests")

from sccp.chain.mempool import Mempool
from sccp.errors import MempoolError
from support import open_test_node

REPLAY_SECONDS = 1.5

service = open_test_node()
print(f"network={service.params.network_id}")


def slow_check_proof(self: object, proof: object, state: object) -> None:
    """Stand in for the chess replay that admission performs."""
    time.sleep(REPLAY_SECONDS)
    raise MempoolError("stand-in replay verdict")


# ``Mempool`` is a slotted class, so the stand-in is installed on the class. This
# is the expensive half of admission in both versions -- inside ``write_lock`` in
# 0.73.0, outside it in 0.74.0 -- so one probe answers for either.
Mempool._check_proof = slow_check_proof  # type: ignore[method-assign]

started = threading.Event()


def submit_proof() -> None:
    started.set()
    try:
        service.announce_proof(
            SimpleNamespace(
                proof_id="a" * 64,
                game_hash="b" * 64,
                network=service.params.network_id,
                model_dump=lambda **_: {},
            )
        )
    except Exception as exc:
        print(f"  proof rejected after the replay: {type(exc).__name__}")


worker = threading.Thread(target=submit_proof, daemon=True)
worker.start()
started.wait()
time.sleep(0.05)  # let the worker take the lock, if it takes one

t0 = time.monotonic()
try:
    service.ingest_block(SimpleNamespace())
except Exception as exc:
    waited = time.monotonic() - t0
    print(f"  ingest_block raised {type(exc).__name__} after {waited:.2f}s")
    print(
        f"  write lock held for ~{REPLAY_SECONDS:.2f}s by the proof path"
        if waited > 0.5
        else "  ingest_block did NOT wait: the proof did not hold the lock"
    )
worker.join()

# Control: the same ingest with nothing holding the lock.
t1 = time.monotonic()
with contextlib.suppress(Exception):
    service.ingest_block(SimpleNamespace())
print(f"control: ingest_block returned in {time.monotonic() - t1:.3f}s with the lock free")
```

### A.3 Measured output

Before the fix (`cee6744`, 0.73.0; this machine, `python docs/audits/probes/lock_hold_poc.py`,
with the probe's stand-in on `add_proof`):

```
network=devnet
  proof rejected after the replay: AttributeError
  ingest_block raised AttributeError after 1.45s
  write lock held for ~1.50s by the proof path
control: ingest_block returned in 0.000s with the lock free
```

After the fix (0.74.0, same command, stand-in on `_check_proof`):

```
network=devnet
  ingest_block raised AttributeError after 0.00s
  ingest_block did NOT wait: the proof did not hold the lock
  proof rejected after the replay: MempoolError
control: ingest_block returned in 0.000s with the lock free
```

The `AttributeError`s are expected and are part of the design of the probe: the proof
is a `SimpleNamespace` with only the fields admission reads, and `ingest_block` is
given an empty one. They are reached *after* the timing has been taken — the point is
that neither call got past the lock until the replay finished, and the control line
shows the same call returning in 0.000 s once nothing holds it.

### A.4 The fix, as a test

The regression test for S-01 asserts the *inverse*: with an expensive admission in
flight, a concurrent `ingest_block` completes in well under the admission time. It
exists as of 0.74.0, in `tests/unit/test_node_concurrency.py`:

```python
def test_a_proof_replay_does_not_hold_the_write_lock(devnet_chain, monkeypatch) -> None:
    service = _service(devnet_chain)
    # ... a stand-in replay that takes REPLAY_SECONDS and sets an event when it
    #     starts, so the measurement is "ingest while the replay sleeps" ...
    assert not replay_over.is_set(), "the ingest outlasted the replay; the test proves nothing"
    assert waited < REPLAY_SECONDS / 2, "...the proof path is holding write_lock again"
```

A second test in the same file, `test_two_admissions_of_one_game_land_once`, pins the
half of the fix that is easiest to lose: both threads pass the cheap checks against
the same snapshot and both replays succeed, so only the re-check under the second
lock keeps one game out of the pool twice.

Both were checked against the old code as well — with `announce_proof` restored to its
0.73.0 shape the first test fails with `ingest_block waited 1.01s` — so the regression
is caught rather than assumed.


## Appendix B — Per-module coverage

`coverage run -m pytest && coverage report`, default marker selection
(`pyproject.toml:103`), 19,331 statements and 6,278 branches over the package:
**86%**. Thirty-six further modules are at 100% and are omitted from the table; the
75 below are every module with at least one uncovered line or partially taken branch.
Sorted by coverage ascending, because that is the order that matters.

| Module | Cover | Stmts | Partial branches |
| --- | --- | --- | --- |
| `cli/bridge.py` | **37%** | 287 | 12 |
| `cli/witness.py` | **52%** | 50 | 1 |
| `cli/matchmaker.py` | **56%** | 76 | 8 |
| `cli/_node_client.py` | **57%** | 146 | 4 |
| `cli/dex.py` | **60%** | 250 | 17 |
| `cli/wallet.py` | **66%** | 187 | 6 |
| `cli/chain.py` | **67%** | 112 | 11 |
| `node/run.py` | **69%** | 155 | 5 |
| `wallet/pending.py` | **71%** | 171 | 14 |
| `node/views.py` | **74%** | 82 | 6 |
| `chess/variants.py` | **76%** | 38 | 2 |
| `chain/finality.py` | **77%** | 153 | 19 |
| `chain/timeout.py` | **77%** | 218 | 29 |
| `cli/faucet.py` | **77%** | 31 | 1 |
| `node/miner.py` | **77%** | 110 | 4 |
| `chain/genesis.py` | **78%** | 496 | 69 |
| `miner/engine_miner.py` | **79%** | 895 | 66 |
| `light/proofs.py` | **81%** | 99 | 5 |
| `protocol/verification.py` | **81%** | 312 | 39 |
| `token_notes.py` | **81%** | 164 | 16 |
| `cli/node.py` | 82% | 529 | 65 |
| `chain/block.py` | 83% | 539 | 55 |
| `cli/_support.py` | 83% | 236 | 11 |
| `cli/verify.py` | 83% | 49 | 4 |
| `miner/matchmaker.py` | 83% | 849 | 75 |
| `variants.py` | 84% | 170 | 11 |
| `witness/service.py` | 84% | 256 | 14 |
| `chain/state.py` | 85% | 915 | 86 |
| `chess/rulesets.py` | 85% | 90 | 4 |
| `cli/token.py` | 85% | 289 | 27 |
| `node/drand.py` | 85% | 88 | 5 |
| `miner/epoch_pipeline.py` | 86% | 177 | 7 |
| `node/faucet.py` | 86% | 79 | 7 |
| `protocol/beacon.py` | 86% | 188 | 19 |
| `protocol/pairing.py` | 86% | 116 | 11 |
| `protocol/transcript.py` | 86% | 249 | 15 |
| `chain/tx.py` | 87% | 793 | 57 |
| `devnet.py` | 87% | 292 | 20 |
| `miner/epoch_follower.py` | 87% | 163 | 11 |
| `miner/block_builder.py` | 88% | 161 | 12 |
| `chain/state_tree.py` | 89% | 245 | 20 |
| `chain/chain.py` | 90% | 293 | 22 |
| `cli/miner.py` | 90% | 160 | 10 |
| `config.py` | 90% | 329 | 15 |
| `node/discovery.py` | 90% | 145 | 3 |
| `protocol/clocks.py` | 90% | 513 | 29 |
| `node/finality.py` | 91% | 61 | 4 |
| `node/service.py` | 91% | 800 | 45 |
| `light/client.py` | 92% | 107 | 2 |
| `light/headers.py` | 92% | 128 | 7 |
| `version.py` | 92% | 24 | 1 |
| `chess/pgn.py` | 93% | 308 | 13 |
| `wallet/service.py` | 93% | 510 | 24 |
| `chain/dex.py` | 94% | 106 | 4 |
| `crypto/pq.py` | 94% | 179 | 3 |
| `bridge/config.py` | 95% | 64 | 0 |
| `chain/mempool.py` | 95% | 321 | 10 |
| `chain/storage.py` | 95% | 257 | 7 |
| `chess/gameplay.py` | 95% | 117 | 1 |
| `crypto/address.py` | 95% | 80 | 2 |
| `node/p2p.py` | 95% | 362 | 10 |
| `bridge/evm.py` | 96% | 231 | 7 |
| `chess/engines.py` | 96% | 223 | 0 |
| `crypto/wallet.py` | 96% | 336 | 5 |
| `node/abuse.py` | 96% | 73 | 3 |
| `transport.py` | 96% | 46 | 1 |
| `chain/difficulty.py` | 97% | 103 | 3 |
| `node/app.py` | 97% | 147 | 2 |
| `ratings.py` | 97% | 232 | 5 |
| `bridge/eth.py` | 98% | 267 | 4 |
| `bridge/orders.py` | 98% | 275 | 3 |
| `chess/fetch.py` | 98% | 263 | 4 |
| `peer_url.py` | 98% | 59 | 0 |
| `protocol/models.py` | 98% | 276 | 3 |
| `node/models.py` | 99% | 465 | 0 |
| **TOTAL (all 111 modules)** | **86%** | **19,331** | **1,122** |
| *the 75 rows above (subtotal)* | — | *18,365* | *1,122* |

The bottom row is the package figure CI gates on; the italic row is what this table
adds up to, and the difference is the 36 all-green modules' statements.

### B.1 How to read it

* **The `cli/` package is the weakest by far** (37–90%, seven modules under 70%) and is
  the least dangerous: a CLI bug is a bad afternoon, not a bad chain. It is also the
  cheapest coverage available, and some of it is not worth buying.
* **The low `chain/` modules are all edge-shaped**: `finality.py` (28 statements and 19
  branches missed) is mostly "what if the attestation set is empty/duplicated/stale";
  `timeout.py` (41 statements, 29 branches) is the same shape. These are the branches
  an adversary picks.
* **`chain/genesis.py` at 78% with 69 partial branches** looks worse than it is: the
  missed lines are almost all *rejection* paths — `_parse_tokens`, `_parse_allocations`,
  `_parse_pools`, `_parse_htlcs` (`genesis.py:270-541`) refusing a malformed genesis
  document, and `_apply_genesis_htlc` walking the HTLC status variants. Those run once
  per network, on documents in this repository, so low coverage there is defensible —
  but it is worth saying out loud that the shipped genesis files only ever take the
  happy path.
* **`node/run.py` at 69%** is the process supervisor — signal handling, restart,
  shutdown ordering. It is the file most likely to be exercised only in production.
* **The crypto and serialization core is uniformly high** — `crypto/` aggregates to
  95%, `protocol/models.py` is 98%, `node/models.py` 99% — which is exactly what the
  second CI gate at 95% already enforces. That gate is working, and it is the model for
  **T-01**. The other 96%+ modules (`bridge/eth.py`, `bridge/orders.py`, `chess/fetch.py`,
  `node/p2p.py`) are high for the same reason: they are either pure encoders or
  exhaustively example-tested.

---

*End of review. Nothing in `src/`, `tests/` or the deploy configuration was modified;
the only files this pass wrote are this document and
`docs/audits/probes/lock_hold_poc.py`.*


## Appendix C — What 0.74.0 did with these findings

The review above is the record of the tree at `cee6744` and has not been rewritten
(apart from Appendix A.3, which now carries both probe runs). This appendix is the
follow-up, and it is deliberately blunt about what a fix does *not* buy: several rows
below say "partly", "not done" or "not done, on purpose", and those reasons are the
useful part.

| Finding | What landed in 0.74.0 | Verdict |
| --- | --- | --- |
| **S-01** | `announce_proof` snapshots the pool's projection under `write_lock`, replays outside it, and retakes the lock for the uniqueness re-check and the insert (`Mempool.check_proof` / `admit_proof` / `proof_view`). Two regression tests in `tests/unit/test_node_concurrency.py`; the probe now prints `ingest_block did NOT wait` | **Fixed**, with the regression test the review asked for (A.4) |
| **C-01** | `settle_block_rewards` + `apply_block_rewards` in `chain/block.py`; the validator and the builder both call them. `tests/property/test_builder_validator_properties.py` now mines with the builder and re-validates with `connect_block`, so the two halves meet on generated bodies instead of on a reviewer's reading | **Fixed**: one arithmetic, one credit order, and a differential test that fails if the builder's coinbase drifts by one base unit |
| **C-02** | `open_block_view` sets all four fields, and both paths call it | **Fixed**: the builder now primes `proof_counts` too, which is inert today and no longer an omission. The differential test pins the fields that *are* observable; the ones that are not (no leaf commits them, no body path reads them) stay pinned by there being one copy of the priming |
| **C-03** | The ordering invariant is stated at the call site and inside `open_block_view`'s docstring | **Fixed** as documentation, which is what the finding asked for |
| **C-04** | `finality_min_weight` defaults to `0`; a `mainnet`/`testnet` params object with a positive floor is refused at load (`PUBLIC_NETWORK_IDS`) | **Fixed**, and the invariant is now enforced rather than remembered |
| **C-05** | `docs/design/PROTOCOL.md` §14.7 and the `HeaderChain` docstring state the operational rule | **Fixed** by option (a). Option (b) — `add(now=...)` — is still open, deliberately: it changes a light client's acceptance rules, which is not a review-response change |
| **C-06** | Nothing; the finding was "these are not bugs" | **No action**, by definition |
| **S-02** | Unknown coverage refuses to pair, logs once per epoch, and is visible in `/v1/status`. `relay_config_from_chain` fills the count in from the node it already asked, and a document may carry a startup `witness_coverage`. The devnet harness and the solo play table opt out explicitly (`require_witnesses = False`), matching the deploy stack | **Fixed** fail-closed. The cost is that a relay started with no node and no count now waits: that is the intended answer, and it is in `CHANGELOG.md` |
| **S-03** | Two paragraphs in `node/faucet.py`'s docstring | **Fixed** (documentation), as recommended |
| **S-04** | Nothing; the contract came back clean | **No action** |
| **T-01** | CI gained `--cov=sccp.chain --cov=sccp.protocol --cov-fail-under=86`. The subset measures 86.9% today. `make cov-consensus` reproduces the gate locally, and `tests/architecture/test_coverage_gates.py` pins all three floors (85 / 95 / 86) against `ci.yml` and asserts a Makefile target runs each — a floor is a string in a YAML file, so "it only moves up" is a test rather than a promise | **Partly done**: the gate exists, the 92% target does not. Closing ~430 decisions is a release of its own, and a red gate protects nothing |
| **T-02** | `files = ["src/sccp", "tests"]`, so `mypy` checks the suite. Three config pieces make the `tests.*` override match at all: `mypy_path = ["src", "."]`, `explicit_package_bases = true`, and a `tests/__init__.py` (this venv's `site-packages` ships its own top-level `tests`, which shadows a namespace directory, so `tests.support` is imported by name). The override relaxes only `disallow_untyped_defs`, `disallow_incomplete_defs` and `disallow_untyped_calls`; `tests/architecture/test_typecheck_coverage.py` pins the whole arrangement. CI runs the same whole scope: the step is `mypy` with no path argument, since an argument overrides `files` and would leave the suite unchecked with nothing failing. A narrowed CI scope was tried for the cold-cache cost and measured to buy little -- 3.3 s against 4.7 s cold, beside an editable install and four pytest runs -- so it was reverted, and the ratchet test fails if the step ever names a path | **Fixed**, and the review's estimate was wrong in both directions: 436 errors, not "a few dozen", *and* the prescribed `module = "tests.*"` override could not have matched anything without the two config pieces above. Several were real: eight epoch assertions sat after a `return` in `tests/unit/test_chain_state.py`, `test_relay_flow.py` defined `_play` twice, and four `reason` attributes in `sccp.errors` were typed `object` instead of the enum they carry |
| **T-03** | `tests/support.test_params` → `default_params`; `PytestReturnNotNoneWarning` is an error in `pyproject.toml` | **Fixed** |
| **T-04** | Three new property suites (`state_tree`, fork choice, `difficulty`) and a header round-trip | **Fixed**: 14 new properties over the four bullets |
| **P-01** | Five file budgets and three method budgets added at current size | **Fixed** |
| **P-02** | `_check_body` derives the merkle root and the duplicate scan from one `txid` pass | **Fixed**: one third of the encoding on the ingest path |
| **P-03** | Nothing | **Not done, on purpose.** A 58-branch split of the function that decides whether a game pays a block reward, in the same commit as a new coverage gate, would leave nobody able to tell which change broke a verdict. The review's own ordering puts it after T-01 |
| **Y-01** | A scheduled `container` job in `ci.yml`; `slow` and `network` markers deleted | **Fixed** |
| **Y-02** | `tests/architecture/test_complexity_ratchet.py` recounts every recorded score with `ruff --ignore-noqa` | **Fixed**, and it immediately caught two stale scores: `verify_win_proof` was recorded as 57 and is 58, `context_from_document` as 26 and is 32 |
| **Y-03** | `docs/audits/README.md`: every document, ISO date, the IDs it opened, and where each was last re-checked | **Fixed** |
| **Y-04** | Nothing; the finding was "do not change these" | **No action** |

Two things the table above cannot show, and that matter more than the row count:

* **Nothing here required a consensus change**, so 0.74.0 is a normal upgrade rather
  than a coordinated one. `finality_min_weight`'s *default* moved, but the shipped
  networks already passed its value explicitly, so no block hash, genesis document or
  `rules_hash` moved.
* **The behavioural change is S-02's**, and it is the one to tell an operator about: a
  relay that cannot learn the epoch's clock-witness count now refuses to pair where it
  used to pair anyway. `--allow-unwitnessed-rounds` is the switch, and the deploy
  stack already sets it.


