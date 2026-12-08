# Bug report — 2026-12-08

A clock-witness quorum anyone can buy, and a slash that keeps the token coinbase

| | |
|---|---|
| **Target** | `sccp` 0.71.0 at `8ae7399` (branch `audit-12-7-26`) |
| **Reviewer** | Cline (second pass, 2026-12-08) |
| **Scope** | the two slash appliers (`chain/timeout.py`, `chain/finality.py`); the clock-witness set and everything that counts it (`chain/state.py`, `chain/timeout.py`, `chain/tx.py`, `protocol/clocks.py`, `protocol/verification.py`); the coinbase accounting they punish (`chain/state.py`, `chain/block.py`) |
| **Out of scope** | §11 clock arithmetic (`chess/pgn.py`), §12 swaps/HTLCs, §14 ratings — read on 12-05 and 12-08 and unchanged since; nothing here re-litigates them |
| **Method** | read each applier against `docs/design/NO_BOND.md` §5–6 and `docs/design/PROTOCOL.md` §8.4/§10, then drive every claim through the real transaction path (`tx.validate_transaction` → `tx.apply_transaction`) on a scratch `State` — no mocks, no monkeypatching, no hand-set "post-state" |
| **Baseline** | `ruff check` clean (239 files), `ruff format --check` clean (239 files), `mypy src` clean (110 files), `pytest` **1894 passed, 12 deselected, 2 warnings in ≈58 s** |
| **Fix status** | **Fixed in 0.72.0.** H-06: `State.active_witnesses` counts a registration only if it predates the epoch it signs for, `ProofContext.witnesses` carries that set to `verify_win_proof`, and `witness_forfeit_payouts` pays only seats in it. M-08: both appliers call `chain/slashing.py:forfeit_pending_rewards`, which empties `immature`/`coinbase_queue` *and* `immature_assets`/`asset_coinbase_queue`, recording the token burn in the new `State.burned_assets`. Regression tests: `tests/unit/test_poc_audit_12_8.py`, `test_chain_block.py`, `test_chain_timeout.py`, `test_chain_finality.py`, `test_chain_tx.py`. Appendix A is the reproduction as found, not the fixed behaviour. |

Two defects, both in the seam between a rule that was *removed* (capital requirements, `NO_BOND.md`) and a guarantee that was *kept* (a slash burns the reward it punishes; a witness quorum must be independent of the parties). Neither is novel code: each is a place where a design decision from `12-05` was implemented in one location and its consequence not carried into the other location that also relies on it.

The first is cheap: `clock_witness_quorum` is 3 on mainnet and each seat costs `min_fee`, so a `timeout_claim` that has no opponent signature behind it costs about 3 000 units — and `register_witness` needs no bond, no win, and no age to supply those seats. The H-03 filter (a seat cannot witness its own match) is correct and holds; it is not an economic barrier, and the claimant simply buys three identities the seats do not name. Appendix A.2 shows a forged flag admitted on a `devnet`-shaped chain by a "witness" registered in the claim's own block for one `min_fee`, which then settles the claim and leaves the accused with no answer to file.

The second is silent: `apply_slash` and `apply_equivocation` forfeit `account.immature` and `account.coinbase_queue` — the *native* coinbase — and leave `account.immature_assets` and `account.asset_coinbase_queue` untouched. A witness whose rewards are denominated in a registered token therefore keeps every unit it earned while it is banned for `ban_blocks`, and `release_matured` mints that queue to it later through the ordinary path. `NO_BOND.md` §5 promises the opposite ("ban + forfeit of pending rewards"); `timeout.py:379-381` and `finality.py:321-325` both restate the promise in their docstrings, which is why the omission reads as correct on inspection.

## 1. Summary

| ID | Severity | Title | Location | Reproduced |
|---|---|---|---|---|
| H-06 | **High** | The clock-witness quorum is purchasable: `register_witness` is unbonded, unaged and unproven, so a claimant can supply the quorum that settles a match it did not win (completes H-03) | `chain/tx.py:858-876`, `chain/tx.py:1268-1275`, `chain/state.py:1187-1212`, `chain/timeout.py:105-120`, `protocol/clocks.py:714-730`, `protocol/verification.py:327-348` | Appendix A.2 |
| M-08 | **Medium** | A slash forfeits only the native coinbase: `immature_assets` / `asset_coinbase_queue` survive and mature to a banned seat | `chain/timeout.py:376-393`, `chain/finality.py:318-339`, `chain/state.py:1458-1471` | Appendix A.1 |

Severity follows the scale used in `BUG_REPORT_12_5_26.md` and `DEEPSEEK_AUDIT_12_8_26.md`: **High** — fix before mainnet, the chain would be wrong or the protocol guarantee is not delivered; **Medium** — a party can be made to misbehave or to waste resources without breaking consensus; **Low** — cosmetic or hard to reach. H-06 is High because it lets a seat finalise a win it did not earn with a signature set it paid for, and the winner's finality weight (`miner_stats.wins`) plus the match reward follow the fabricated result; it is the economic half of H-03 and the two must be read together. M-08 is Medium: no third party loses funds and the ledger stays consistent, but the documented punishment is not applied, and it compounds with H-06 (a bought witness that is later caught equivocating keeps its token-denominated earnings).

## 2. H-06 — the clock-witness quorum is purchasable

### Location

| File | Lines | What |
|---|---|---|
| `src/sccp/chain/tx.py` | 858-876 | `_validate_register_witness`: the whole rule set for a witness seat — a ban check and the fee. Its docstring states the intent: "A witness seat has no bond and no expiry … Nothing locks or releases capital, so the only checks are the ban and the fee." |
| `src/sccp/chain/tx.py` | 1268-1275 | `_apply_register_witness`: inserts `WitnessRecord(public_key, registered_at_height=height)` and nothing else |
| `src/sccp/chain/state.py` | 1187-1212 | `State.active_witnesses`: the witness set is *every* registered witness (no bond, no age, no weight) unioned with the epoch roster |
| `src/sccp/chain/timeout.py` | 105-120 | `_match_witnesses`: that set minus the certificate's two seats — the only filter a claim's receipts face |
| `src/sccp/chain/timeout.py` | 185-186, 206-207 | the flag and window receipts are checked against `_match_witnesses(...)` with `quorum=params.clock_witness_quorum` |
| `src/sccp/protocol/clocks.py` | 714-730 | `independent_witness_keys`: the H-03 filter, by address, against the two seats |
| `src/sccp/protocol/verification.py` | 327-348 | the `time_forfeit` + `timeout_claim_id` exception: only the *winner's* result signature is required |
| `src/sccp/config.py` | 829, 835, 883, 889 | `min_fee` = 1 000 on both networks; `clock_witness_quorum` = 1 (testnet/devnet) and 3 (mainnet) |

### Description

H-03 removed a real hole: because clock-witness duty is folded into the miner set (`state.py:1202-1212`), both players of every match are witnesses *of* that match, so `independent_witness_keys` now subtracts the certificate's two seats and neither player can sign the receipt that accuses its opponent. That fix is correct and complete **as a filter** — it is covered by `tests/unit/test_poc_audit_12_8.py::test_the_claimant_can_no_longer_witness_its_own_timeout_claim`, which still passes, and Appendix A.2's control shows the only remaining gate on a witness key is the record itself.

What the filter cannot do is make the *remaining* seats expensive or committed. `register_witness` is a plain transaction: the sender pays `min_fee`, is not banned, and holds `clock_witness_quorum` receipts' worth of signing power immediately — including, as Appendix A.2 measures, for an epoch that **closed before the record was written**, because `active_witnesses` never reads `registered_at_height`. There is no bond to lose (`NO_BOND.md` §3/§5 is explicit that this is deliberate), no minimum age, no requirement to have played or won a game, no availability commitment, and no cap on the number of registered witnesses. So a claimant that cannot obtain its opponent's result signature can obtain something cheaper: `clock_witness_quorum` fresh identities that are *not* named in the certificate.

The pre-existing gate at `verification.py:327-348` then does the rest of the work for the attacker. A `time_forfeit` proof that names a `timeout_claim_id` is allowed to omit exactly one result signature (`claim_exception`), and the one signature that must still be present is the **winner's own** (`verification.py:347-348`). The opponent's agreement was never required on that path — only the clock evidence, and the clock evidence is whatever the witnesses say it is (`verify_clock_evidence` checks self-consistency and the witness set, not the loser's machine). The entire independent check on a claimed flag is therefore: "did `quorum` addresses outside `{white, black}` sign this?" — and addresses are purchasable at `min_fee` each.

### Attack

1. White plays a match to a position it is losing, or simply stops; the flag is only reachable after `deadline_height`, which the attacker controls by waiting.
2. White registers `q` new accounts, `W₁…W_q`, each as a witness (`REGISTER_WITNESS`, empty payload, fee `min_fee`). Total capital committed: `q × min_fee`, none of it locked. No roster seat, no availability, no win, no bond — `tx.py:858-876` checks nothing else.
3. White builds a `ClockEvidence` whose `final` receipt is a `FlagReceipt` naming black's seat with a `black_ms` above the limit at the claim's ply, signed by `W₁…W_q`. The window receipts before it are signed by the same puppets. A fabricated clock needs no cooperation from the opponent, so the values are chosen, not observed.
4. White submits `TIMEOUT_CLAIM` signed by itself, paying one more `min_fee`.
5. `validate_claim` verifies the receipts against `active_witnesses(epoch) \ {white, black}` at quorum `q` — satisfied — and the claim is admitted. After `timeout_dispute_window`, `finalise_claim` makes it final, and a `time_forfeit` proof can carry it.
6. The block that includes that proof books black's loss as white's win: `miner_stats.wins += 1` for white (finality weight), the win counts toward `wins_required`, and `witness_forfeit_payouts` (`chain/block.py:402-447`) pays `subsidy × witness_time_forfeit_share_bps / 10_000` to the puppet witnesses named in `clock_evidence.final.witnesses`.
7. Cost on mainnet: `3 × 1 000 + 1 000 = 4 000` units of fees (plus one `min_fee` transfer per fresh puppet address if the attacker has no funded key to spend from). Against that, the block that carries the proof pays `witness_time_forfeit_share_bps = 1_000` of its own subsidy to the puppets named in `clock_evidence.final.witnesses` — 10 % of `subsidy = 50 COINS` is 5 COINS = 500 000 000 units, taken out of the miner's coinbase and handed to the attacker's keys. So the forgery is not merely cheap, it is net-profitable the first time it is exercised, which is why the fee gate in `tx.py:858-876` cannot be the whole defence. On testnet/devnet `clock_witness_quorum = 1`, so one 1 000-unit registration suffices — which is what Appendix A.2 demonstrates.
8. Cleanup is free: the puppets need no deregistration, and if one is ever slashed for equivocation it forfeits only its own coinbase (and, per M-08, not even the token part of it).

The same blindness shows up one layer up: `miner/matchmaker.py:968-1000` decides whether an epoch can settle a flag from `active_witnesses(epoch)` minus `MATCH_SEATS`, so a relay told about the puppets will open rounds whose only witnesses are the ones the eventual claimant paid for. The gate is not itself the vulnerability — it counts the same set — so a fix has to change the set, not the gate.

### Impact

A seat can finalise a `time_forfeit` — and, since the certificate is the attacker's own construction, a flag at any ply it likes — without its opponent's signature and without a single honest witness. That is exactly the outcome H-03 was filed to prevent, reached with money instead of through the seat filter, and it is repeatable per match at a cost far below a match reward. It also turns witness coverage from a liveness property into a statement about who has paid, and lets a puppet set satisfy the relay coverage gate for a round it intends to steal.

Two mitigations that look like they should stop it do not. `proof.clock_evidence` is re-verified on the *proof* path against a map that is **wider** than the claim path's: `State.public_keys()` (`state.py:1146-1160`, passed at `block.py:727`) is every account with a registered key, not the epoch's witness set — so an account that has never registered anything still supplies a usable witness key there, and the proof path asks for no registration at all. `independent_witness_keys` still removes the two seats (`clocks.py:714-730`, applied at `clocks.py:781`, `clocks.py:875` and `timeout.py:120`), so H-03's filter holds on both paths, but the quorum that verifies the proof is not the set the claim was bound to. And a disputing opponent has no evidence to answer with: `TIMEOUT_DISPUTE` exists, but the receipts are internally consistent by construction, and the dispute is decided on those same receipts.

### Fix

The lever `NO_BOND.md` deliberately left free is **age**, and it is already derivable from consensus state without a new parameter: `WitnessRecord.registered_at_height` plus `epoch_start_height(epoch, params)` (`src/sccp/chain/state.py:62-66`).

1. **Age-gate the seats** (recommended). A witness counts for a match opened in `epoch` only if `witness.registered_at_height < epoch_start_height(certificate.epoch, params)`. Roster members pass by construction — the roster is an epoch-start snapshot (`state.py:1209-1212`) — so only the unbonded standing registrations are affected. Apply the filter inside `State.active_witnesses` behind the same signature (the caller already passes the certificate's epoch for every consensus use), so `_match_witnesses`, `verify_clock_evidence` and the relay's coverage count all move together; leaving one caller on the unfiltered set is how H-03 and H-06 both happened. A puppet then has to be bought a full epoch (`epoch_length` blocks) *before* the match it will lie about, and its registration sits in the ledger for that whole epoch.
2. **Pay only seats that count.** `witness_forfeit_payouts` (`block.py:402-447`) pays any address in `clock_evidence.final.witnesses`; pay only addresses that pass (1), so a bought witness cannot be reimbursed by the block it helped forge.
3. **Optional, and cheaper to reason about:** require non-zero finality weight (`miner_stats.wins > 0`) *or* roster membership for witness duty, mirroring H-05's argument that accumulated weight is the thing worth attacking; or add an explicit `witness_maturity_blocks` parameter to `NetworkParams` (the age rule in (1) with a tunable constant). Either adds a field to the params hash, so it has to be a from-genesis rules change — (1) adds no parameter but still changes which blocks are valid, so it too needs a coordinated upgrade plus a `PROTOCOL.md` §8.4 sentence saying a witness must predate the epoch it witnesses.

Each option needs the same regression test: register a witness inside the match's own epoch and assert the claim is refused. Appendix A.2 is that test, inverted. Whichever is chosen, the filter has to reach `State.public_keys()` as well — otherwise `verify_win_proof` keeps accepting `clock_evidence` signed by accounts that never had witness standing, and the claim path is the only place the rule is enforced.

## 3. M-08 — a slash forfeits the native coinbase but not the token coinbase

### Location

| File | Lines | What |
|---|---|---|
| `src/sccp/chain/timeout.py` | 376-393 | `apply_slash`: `forfeited = account.immature`, `account.immature = 0`, `account.coinbase_queue.clear()` — the two native fields only |
| `src/sccp/chain/finality.py` | 318-339 | `apply_equivocation`: the identical three lines for the checkpoint case |
| `src/sccp/chain/state.py` | 1380-1389 | `credit_asset_coinbase`: a variant block reward lands in `account.immature_assets[asset]` *and* `account.asset_coinbase_queue`, with `minted_assets[asset]` as the issuance counter |
| `src/sccp/chain/state.py` | 1439-1473 | `release_matured`: the native queue and `asset_coinbase_queue` are released independently; the token leg adds to `account.assets[asset]` |
| `src/sccp/chain/block.py` | 1267-1275 | `connect_block` credits every variant reward through `credit_asset_coinbase` — the token coinbase is an ordinary block reward, not an exotic path |
| `docs/design/NO_BOND.md` | 58, 142-160 | the promise: "equivocation → ban + **forfeit of pending rewards**", "Burn pending (immature) rewards … the stake is the seat's own unvested earnings" |

### Description

`Account` carries two parallel coinbase ledgers: `immature` / `coinbase_queue` for the native subsidy and `immature_assets` / `asset_coinbase_queue` for every non-native variant reward (a chain-registered token's block subsidy, `state.py:1380-1389`). `release_matured` handles both legs (`state.py:1444-1472`), so the two ledgers behave identically for every purpose except one: the slash.

Both appliers forfeit `account.immature` and clear `account.coinbase_queue`, then stop. `account.immature_assets` keeps its balances and `account.asset_coinbase_queue` keeps its entries, so the next `connect_block` — `coinbase_maturity` blocks later (20 on devnet, 40 on testnet, 100 on mainnet — `config.py:827, 881, 933`), when `release_matured` runs — moves the whole asset queue into `account.assets[asset]`, spendable, transferable and swappable, while the account is still serving its `ban_blocks` sentence. Appendix A.1 measures it: a witness holding `5 COINS` of native coinbase and `5 COINS` of a `c960`-denominated coinbase at height 10 is slashed at height 10, `burned` rises by exactly `500 000 000` (native), `immature` is 0 and `coinbase_queue` is empty — and `immature_assets == {"c960": 500_000_000}` with `asset_coinbase_queue == [(10, 500_000_000, "c960")]` intact. `release_matured(30)` then returns `0` native and sets `assets["c960"] = 500 000 000`. The checkpoint path behaves identically (second half of A.1).

This is the one place the split ledgers were not carried through, and the docstrings make it invisible: `apply_slash` says it forfeits "its unvested coinbase earnings" (`timeout.py:379-381`) and `apply_equivocation` says "its unvested coinbase earnings (`Account.immature`) are forfeited" (`finality.py:321-325`). Both are true statements about a *strict subset* of what it earns, and both read as complete because they name the field they clear.

### Impact

The documented deterrent is not applied to a whole class of rewards, and the class is not hypothetical: a `time_forfeit` proof mints token coinbase for the miner whenever the block carries a variant proof (`minted_variant_rewards`, `block.py:450-487`), and `witness_forfeit_payouts` pays the settling witnesses out of a *native* subsidy slice — so a seat whose work is a token-variant win accrues token coinbase. For a seat that only ever mines a registered token, the burn half of the punishment is empty: the slash costs it the ban and its `miner_stats.wins` (still real costs), but zero units of value, and it keeps every unvested reward. It also breaks the accounting the design relies on: `state.burned` is the only burn counter (`state.py`, `connect_block`), so the ledger reports a smaller burn than `NO_BOND.md` §5 describes, and there is no `burned_assets` equivalent to record what *should* have been destroyed.

The compounding case is the one to note: a puppet bought under H-06 that is later caught equivocating (two contradictory receipts) forfeits at most its native dust and keeps the token rewards the forged claims earned it — so the two findings together turn "buy a witness, get caught, lose your earnings" into "buy a witness, keep the earnings".

### Fix

Mirror the native forfeit, in both appliers:

```python
forfeited = account.immature
account.immature = 0
account.coinbase_queue.clear()
forfeited_assets = dict(account.immature_assets)
account.immature_assets.clear()
account.asset_coinbase_queue.clear()
state.burned += forfeited
for asset, amount in forfeited_assets.items():
    state.burned_assets[asset] = state.burned_assets.get(asset, 0) + amount
```

Three consequences to plan for rather than discover:

1. `Account.as_dict()` (`state.py:168-194`) commits `immature_assets` and `asset_coinbase_queue`, so both appliers are already under `state_root`; adding `State.burned_assets` changes the root layout and therefore has to be a from-genesis rules change with a `rules_hash`/genesis bump (the same treatment H-05 got), not a hotfix on a live chain. If a burn counter per asset is unwanted, the minimum correct fix is the two `.clear()` calls alone — those change no leaf *shape*, only values, so they still move state roots and still need a coordinated upgrade, but no new field.
2. `release_matured` needs no change: with the queue cleared there is nothing left to release, and `max(0, ...)` already guards a mismatched pair.
3. Add the inverted version of Appendix A.1 as a regression test for both the witness and the checkpoint path, plus one asserting the invariant `sum(account.immature_assets.values()) == sum(amount for _, amount, _ in account.asset_coinbase_queue)` and that one is never non-empty while the other is empty. `tests/unit/test_chain_timeout.py:444-460` is the closest existing test and only exercises the native fields.

## 4. Read and found sound (so the next pass need not repeat it)

1. **H-03's fix holds on the claim-less path.** `verification.py:327-348` requires both seats' result signatures unless the proof names a `timeout_claim_id` (`claim_exception`) or carries `move_evidence` (`checkmate_exception`), and in either exception the signature that must remain is the winner's own. A forged `time_forfeit` therefore cannot be built from witness signatures alone without a claim; the claim is the choke point, which is why H-06 is filed against claim admission rather than against the proof. The self-witnessing half of H-03 is separately covered by `tests/unit/test_poc_audit_12_8.py::test_the_claimant_can_no_longer_witness_its_own_timeout_claim` and `::test_a_roster_player_is_not_a_witness_for_its_own_match`, both of which pass at `8ae7399`.
2. **`State.copy()` is a sound deep copy for everything that is mutated in place.** `state.py:1842-1877` clones every `Account` (own asset maps, own queues, `Account.clone`), and `deepcopy`s exactly the record families that are edited after insertion — `miner_stats`, `epochs`, `availability`, `timeout_claims`, `pools`, `htlcs` (see the in-place writes at `state.py:1587`, `timeout.py:284`, `timeout.py:305`, `tx.py:1569-1580`). The shallow `dict(...)` copies hold only records the code replaces or deletes rather than mutates: `witnesses` (`tx.py:1272` assigns a new record, `timeout.py:393`/`finality.py:339` pop), `swap_commits` (`tx.py:1477` insert, `state.py:1407` delete), and `tokens` (no in-place field write anywhere in `src`; the record is documented immutable once created). `difficulty` is shared across copies by design and is `@dataclass(frozen=True)` (`chain/difficulty.py:44-55`), so sharing cannot leak. A mutation-leak repro was attempted and produced no divergence.
3. **`release_matured` is consistent with both credit paths.** `state.py:1439-1473` releases the native and token legs independently, decrements `immature`/`immature_assets` with a `max(0, …)` guard, and drains the queue it releases, so a second call in the same block moves nothing (it returns 0, not the same total twice). M-08 is a defect in the *slash*, not in maturity.
4. **No double-mint or supply break in the witness pay-out.** `witness_forfeit_payouts` (`block.py:402-447`) computes `subsidy * witness_time_forfeit_share_bps // 10_000`, splits it `// len(witnesses)`, and the block's coinbase check subtracts the total returned (`expected_value = subsidy - witness_slice + fees - …`, `block.py:1226-1247`), so total issuance is unchanged; `witness_time_forfeit_share_bps` is 1 000 on both networks (`config.py:834, 888`), and a block with no `time_forfeit` proof that names a claim pays nobody.
5. **`register_witness` cannot be used to inflate finality weight.** `MinerStats.wins` is only moved by `_apply_proof` (winner) and reset by the two slashes; a witness record confers no weight, so H-06 is a claim-settlement hole and not a finality-weight hole.

## 5. Tooling baseline

Run from a clean tree at `8ae7399`, `.venv` Python 3.13:

| Command | Result |
|---|---|
| `ruff check src tests` | clean (239 files) |
| `ruff format --check src tests` | clean (239 files) |
| `mypy src` | `Success: no issues found in 110 source files` |
| `pytest` (default `addopts`: engine/adversarial/slow/network/container deselected) | **1894 passed, 12 deselected, 2 warnings** (57.7 s, 57.7 s and 60.7 s on three clean runs) |

The two warnings are a `StarletteDeprecationWarning` raised from `fastapi/testclient.py` re-exporting `starlette.testclient` (a dependency, not this repo) and a `PytestReturnNotNoneWarning` for `tests/unit/test_light.py::test_params`, which is a fixture-shaped helper collected as a test; both predate this report and neither is a finding. The reproduction tests in Appendix A are not part of that baseline — they were run standalone and deleted, in keeping with `BUG_REPORT_12_5_26.md`, so the tree is unmodified apart from this file.

## Appendix A — reproductions

The repros were run as `tests/unit/test_tmp_appendix.py` from a worktree at `8ae7399` with `.venv/bin/python -m pytest tests/unit/test_tmp_appendix.py -s`, reusing that suite's real fixtures (`signed_match`, `timeout_state`, `live_chain`, `protocol_accounts`) so the state is built by the shipped code — no mocks and no monkeypatching. The code below is that file verbatim (extracted from this document and re-run, so the blocks and the outputs cannot drift). The file was deleted after capture; the tree differs from `8ae7399` only by this report.

The scratch module's imports, shared by both tests:

```python
from __future__ import annotations

from typing import Any

import pytest

from sccp.chain import timeout
from sccp.chain.block import checkpoint_hash
from sccp.chain.finality import sign_attestation
from sccp.chain.state import epoch_end_height, epoch_of
from sccp.chain.tx import apply_transaction, sign_transaction, txid, validate_transaction
from sccp.crypto.address import encode_address
from sccp.crypto.pq import hybrid_keypair_from_seed
from sccp.errors import TimeoutClaimError
from sccp.protocol.clocks import FIXED_TIME_CONTROL, build_clock_evidence, sign_receipt
from sccp.protocol.models import FlagReceipt, Transaction, TxType

from unit.test_chain_timeout import (  # noqa: F401  (the fixtures under test)
    COINS,
    HEIGHT,
    _claim_tx,
    _receipts,
    _slash_tx,
    timeout_state,
)


def _show(tag: str, text: str) -> None:
    print(f"[{tag}] {text}")
```

### A.1 M-08 — the token coinbase survives the slash

Clock-witness path, through the real `SLASH_EVIDENCE` transaction (`validate_transaction` → `apply_transaction`):

```python
def test_a1_clock_slash_forfeits_only_the_native_coinbase(signed_match, timeout_state):
    tag = "clock slash"
    address = signed_match.accounts["carol"].address
    timeout_state.credit_coinbase(address, 5 * COINS, HEIGHT)                # native reward
    timeout_state.credit_asset_coinbase(address, "c960", 5 * COINS, HEIGHT)  # token reward
    burned_before = timeout_state.burned
    tx = _slash_tx(signed_match, _receipts(signed_match))   # two contradictory receipts
    validate_transaction(tx, timeout_state.params, timeout_state, height=HEIGHT)
    apply_transaction(timeout_state, tx, height=HEIGHT)      # -> timeout.apply_slash

    account = timeout_state.account(address)
    _show(tag, f"immature = {account.immature}")
    _show(tag, f"coinbase_queue = {account.coinbase_queue}")
    _show(tag, f"immature_assets = {account.immature_assets}")
    _show(tag, f"asset_coinbase_queue = {account.asset_coinbase_queue}")
    _show(tag, f"burned delta = {timeout_state.burned - burned_before}")
    _show(tag, f"banned_until = {account.banned_until}")
    released = timeout_state.release_matured(HEIGHT + timeout_state.params.coinbase_maturity)
    _show(tag, f"release_matured native = {released}")
    _show(tag, f"balance = {account.balance} assets = {account.assets}")
```

Output:

```
[clock slash] immature = 0
[clock slash] coinbase_queue = []
[clock slash] immature_assets = {'c960': 500000000}
[clock slash] asset_coinbase_queue = [(10, 500000000, 'c960')]
[clock slash] burned delta = 500000000
[clock slash] banned_until = 60
[clock slash] release_matured native = 0
[clock slash] balance = 10000000000 assets = {'c960': 500000000}
```

`5 COINS` = 500 000 000 units. The native half of the forfeit fires exactly as documented (and `banned_until = 60` shows the ban at `HEIGHT + ban_blocks`); the token half does not move at all, and 20 blocks later the queue has become a spendable `assets["c960"]` balance while the account is still banned.

Checkpoint path, through the real `SLASH_EQUIVOCATION` transaction on a mined chain:

```python
def test_a1_checkpoint_slash_forfeits_only_the_native_coinbase(live_chain, protocol_accounts):
    tag = "checkpoint slash"
    chain, alice = live_chain.chain, protocol_accounts["alice"]
    first = sign_attestation(alice.keypair, network=chain.params.network_id,
                             height=3, block_hash=checkpoint_hash(chain.block_at_height(3).header),
                             signer=alice.address)
    second = sign_attestation(alice.keypair, network=chain.params.network_id,
                              height=3, block_hash="ab" * 32, signer=alice.address)
    state = chain.state.copy()
    state.credit_coinbase(alice.address, 5 * COINS, 3)
    state.credit_asset_coinbase(alice.address, "c960", 5 * COINS, 3)
    tx = Transaction(network=chain.params.network_id, type=TxType.SLASH_EQUIVOCATION,
                     sender=live_chain.faucet_address, fee=chain.params.min_fee,
                     nonce=state.account(live_chain.faucet_address).nonce,
                     payload={"first": first.model_dump(mode="json"),
                              "second": second.model_dump(mode="json"),
                              "public_key": live_chain.faucet.public_key_hex})
    signed = sign_transaction(live_chain.faucet, tx)
    validate_transaction(signed, chain.params, state, height=4)
    burned_before = state.burned
    apply_transaction(state, signed, height=4)               # -> finality.apply_equivocation

    account = state.account(alice.address)
    _show(tag, f"immature = {account.immature}")
    _show(tag, f"immature_assets = {account.immature_assets}")
    _show(tag, f"asset_coinbase_queue = {account.asset_coinbase_queue}")
    _show(tag, f"burned delta = {state.burned - burned_before}")
    _show(tag, f"banned_until = {account.banned_until}")
    released = state.release_matured(4 + chain.params.coinbase_maturity)
    _show(tag, f"release_matured native = {released}")
    _show(tag, f"assets = {account.assets}")
```

Output:

```
[checkpoint slash] immature = 0
[checkpoint slash] immature_assets = {'c960': 500000000}
[checkpoint slash] asset_coinbase_queue = [(3, 500000000, 'c960')]
[checkpoint slash] burned delta = 500000000
[checkpoint slash] banned_until = 54
[checkpoint slash] release_matured native = 15000008000
[checkpoint slash] assets = {'c960': 500000000}
```

Same result: `burned` grows by the native `5 COINS` only, and the token reward is released to a banned seat. (`release_matured` returns 15 000 008 000 here because it sums every account's matured native coinbase on that chain; Alice's own contribution is 0, which is the point.)

### A.2 H-06 — one `register_witness` transaction buys a usable quorum seat

```python
def test_a2_a_purchased_witness_counts_for_the_epoch_it_was_bought_in(signed_match, timeout_state):
    tag = "H-06"
    certificate, params = signed_match.certificate, timeout_state.params
    puppet_key = hybrid_keypair_from_seed(bytes([7]) * 32)
    puppet = encode_address(puppet_key.public_key_bytes, params)

    # The only setup cost: one ordinary transaction, at the same height as the claim.
    entry = timeout_state.ensure(puppet)
    entry.public_key = puppet_key.public_key_hex
    entry.balance = COINS                                # as if one transfer had funded it
    register = sign_transaction(puppet_key, Transaction(
        network=certificate.network, type=TxType.REGISTER_WITNESS, sender=puppet,
        nonce=0, fee=params.min_fee, payload={"public_key": puppet_key.public_key_hex}))
    validate_transaction(register, params, timeout_state, height=HEIGHT)
    apply_transaction(timeout_state, register, height=HEIGHT)

    registered_at = timeout_state.witnesses[puppet].registered_at_height
    _show(tag, f"quorum = {params.clock_witness_quorum} min_fee = {params.min_fee}")
    _show(tag, f"puppet registered_at_height = {registered_at}")
    _show(tag, f"puppet active for epoch {certificate.epoch} -> "
               f"{puppet in timeout_state.active_witnesses(certificate.epoch)}")

    # The forged claim: a flag receipt the accused never signed, witnessed by the puppet.
    forged = _claim_tx(signed_match, evidence=_puppet_evidence(signed_match, puppet_key, puppet))
    validate_transaction(forged, params, timeout_state, height=HEIGHT)
    _show(tag, "forged claim admitted")
    record = timeout.validate_claim(timeout_state, forged, HEIGHT)
    apply_transaction(timeout_state, forged, height=HEIGHT)
    settled = timeout.finalise_claim(timeout_state, txid(forged), record.deadline_height + 1)
    _show(tag, f"claimant is white: {record.claimant == certificate.white}")
    _show(tag, f"accused is the opponent: {record.accused == certificate.black}")
    _show(tag, f"epoch of HEIGHT = {epoch_of(HEIGHT, params)} | epoch {certificate.epoch} "
               f"ended at {epoch_end_height(certificate.epoch, params)}")
    _show(tag, f"claim finalised at height = {settled.finalised_height}")
    _show(tag, f"claim stored under {txid(forged) in timeout_state.timeout_claims}")

    # A key with no record at all is still refused, so the gate is the record, not the key.
    stranger_key = hybrid_keypair_from_seed(bytes([10]) * 32)
    stranger = encode_address(stranger_key.public_key_bytes, params)
    timeout_state.ensure(stranger).public_key = stranger_key.public_key_hex
    unregistered = _claim_tx(signed_match,
                             evidence=_puppet_evidence(signed_match, stranger_key, stranger),
                             nonce=1)        # the claimant seat's nonce, after `forged`
    with pytest.raises(TimeoutClaimError, match="witness verification"):
        validate_transaction(unregistered, params, timeout_state, height=HEIGHT)
    _show(tag, "an unregistered key is still refused")
```

`_puppet_evidence` is `_flag_evidence` from `tests/unit/test_chain_timeout.py` with the receipt signed by the puppet's key and `signers=((puppet, puppet_key),)`:

```python
def _puppet_evidence(match: Any, key: Any, address: str) -> Any:
    certificate = match.certificate
    receipt = sign_receipt(
        FlagReceipt(
            match_id=certificate.match_id,
            ply=len(certificate.opening.moves) + 1,
            seat=certificate.black,
            received_at_ms=1_000_000,
            white_ms=1_500_000,
            black_ms=0,
        ),
        key,
        network=certificate.network,
    )
    return build_clock_evidence(
        network=certificate.network,
        time_control=FIXED_TIME_CONTROL,
        receipts=(),
        final=receipt,
        signers=((address, key),),
    )
```

Output:

```
[H-06] quorum = 1 min_fee = 1000
[H-06] puppet registered_at_height = 10
[H-06] puppet active for epoch 3 -> True
[H-06] forged claim admitted
[H-06] claimant is white: True
[H-06] accused is the opponent: True
[H-06] epoch of HEIGHT = 10 | epoch 3 ended at 3
[H-06] claim finalised at height = 13
[H-06] claim stored under True
[H-06] an unregistered key is still refused
```

Read the third line against the second and the seventh: the puppet is registered at height 10, the chain is at epoch 10, epoch 3 **ended at height 3**, and the puppet is still an authority for epoch 3. `active_witnesses` (`state.py:1187-1212`) copies every `state.witnesses` entry without looking at `registered_at_height`, so the witness set for a closed epoch is still open to additions — an attacker does not even have to register before the match, only before the claim. On this devnet-shaped chain `clock_witness_quorum` is 1 and `min_fee` is 1 000, so the forgery itself costs one `REGISTER_WITNESS` fee plus one `TIMEOUT_CLAIM` fee — 2 000 units of which 1 000 is the fee the claim would pay anyway; on mainnet it is `3 × 1 000 + 1 000 = 4 000`, and funding fresh addresses adds one `min_fee` transfer each if the attacker has no funded key to spend from (the repro sets `entry.balance` directly to isolate the registration cost). The fourth to sixth lines are the payoff: the record names the real opponent and a real certificate, so it is indistinguishable from an honest timeout — `apply_transaction` stores it and `finalise_claim` settles it at `deadline_height + 1` (line eight) with no answer required. The last line is the control: a key with no record at all is refused, so the record — and its fee — is the only thing standing between an attacker and a quorum seat. Nothing else is checked: not balance, not age, not wins, not roster membership, not whether the epoch closed before the record was written.
