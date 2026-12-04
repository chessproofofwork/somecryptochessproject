# Bug report — 2026-12-03 (the opponent cooldown: the relay's hint and the block's rule read different state)

| | |
| --- | --- |
| **Reviewer** | Cline (AI-assisted review), steered and spot-checked by the project owner |
| **Date** | 2026-12-03 |
| **Target** | commit `7c5a92f` (branch `audit-12-3-26`), `sccp 0.57.0` |
| **Scope** | The `opponent_cooldown` rule end to end: `src/sccp/chain/{state,block,mempool}.py`, `src/sccp/protocol/{pairing,verification}.py`, `src/sccp/miner/{matchmaker,epoch_follower}.py`, `src/sccp/config.py`, `docs/design/PROTOCOL.md` sections 7 and 12.2, and the browser mirrors `src/web/src/lib/{verify,proof}.ts` with `src/web/src/views/Play.tsx` |
| **Out of scope** | The DEX, the HTLC bridge, the wallet seed/KDF path, gossip, finality, the chess engine and PGN replay, the economics of bonds and rewards, and anything requiring a network |
| **Method** | Every writer and reader of `MinerStats.last_opponent_epoch` and `EpochRecord.roster[*].recent_opponents` traced to its call site; one chain-level proof of concept (Appendix A) that drives the relay's own `pair()`, then `verify_win_proof`, `Mempool.add_proof` and `check_proof` on the same proof; a read of every test that touches the cooldown (Section 4); baseline `ruff`, `mypy` and the full suite before and after; a read-through of the browser-side mirrors |
| **Baseline** | `ruff check src tests` clean, `ruff format --check` clean, `mypy src` clean (102 files), `pytest` green (Section 5). Nothing below is caught by the suite as it stands, and nothing in this report changes a file. |

> **Status (2026-12-03, `sccp 0.59.0`).** The tree moved after this report was
> written: `702c407` ("revert anti-collusion logic", 0.58.0) removed the
> funder/subnet/ASN projection and the registration `endpoint`, which leaves the
> cooldown as pairing's only soft constraint, and `9cb8d18` edited section 7 of
> `PROTOCOL.md`. Re-run against that tree, **H-01 reproduces unchanged** -- the
> epoch-4 hint is empty beside counters that already name the opponent, `pair()`
> returns the rematch, `verify_win_proof` accepts it, and the mempool and
> `check_proof` both refuse it -- M-02 is untouched, and L-03 is still live in
> sections 7 and 12.2. All three are fixed in 0.59.0 by deleting the live-counter
> branch rather than by adding a third reader; section 7 records the fix and where
> 3.1.6 A's sketch was wrong.

The cooldown is the one rule in this tree with two readers that have to agree.
`pair()` steers the relay away from a rematch by reading each miner's
`recent_opponents` off the epoch record, and `check_proof` refuses a proof that
breaks the same rule. `docs/design/PROTOCOL.md:1520-1523` states the contract in
one sentence: "the winner's `MinerStats.last_opponent_epoch` decides both the
roster's `recent_opponents` and this rejection, so a relay reading the roster and
a block checking the proof measure the same window."

They do not measure the same window. The roster's copy is a **snapshot taken at
the epoch boundary** (`State.open_epoch`); the rejection reads the same mapping
**live, at the height the proof settles**, which can be `claim_window` blocks
later. And the gap is not a corner case: a proof for epoch `e` becomes settleable
for the first time at `epoch_end_height(e) + 1`, which *is* the first height of
epoch `e + 1` -- the exact block that opens epoch `e + 1`'s roster, and
`connect_block` opens that roster before it applies the block's own proofs
(`chain/block.py:1094` before `:1117`). So at every boundary, by construction,
the new record's `recent_opponents` cannot contain a single opponent from the
epoch that just ended.

On a network with `opponent_cooldown > 0` -- mainnet, at `4` -- that turns into
games that are played and can never be claimed: the relay derives a rematch it
has no way to know about, `verify_win_proof` accepts the proof, and both
`Mempool.add_proof` and `check_proof` refuse it. Nobody can settle the game, and
the winner's reward is simply not there. The same arithmetic sinks a second
game in an epoch more often than that: two rounds of one epoch are paired
independently, so a small roster can meet itself twice inside one epoch, and the
second proof is refused for the same reason (`proof.epoch - last == 0`).

Nothing here is a consensus split: every node computes the same answer from the
same state, so the chain stays consistent. It is worse in a quieter way -- the
protocol pays for games it then declines to record. On mainnet's schedule
(`epoch_length=20`, `rounds_per_epoch=5`, `claim_window=144`,
`opponent_cooldown=4`) the relay's avoidance behaves like a *one-epoch* window
rather than a four-epoch one, and a roster small enough to repeat a pair silently
burns the repeat.

The companion finding is that the offline verifier cannot see the rule at all
(M-02): `ProofContext` carries no `MinerStats`, so `verify_win_proof` -- which
`sccp verify proof` runs and the wallet's own tab mirrors in miniature -- has no
cooldown test, and it will certify a proof every node refuses. The PoC in
Appendix A shows all three readers disagreeing about one proof.

L-03 is the documentation line quoted above: with H-01 in the tree, PROTOCOL.md
describes a property the code does not have.

---

## 1. Summary

| ID | Severity | Area | Finding |
| --- | --- | --- | --- |
| H-01 | **High** | Incentives / protocol | The cooldown is enforced against **live** `MinerStats` (`chain/block.py:760-766`) while the relay's only avoidance data is the **epoch-boundary snapshot** the same mapping produced (`chain/state.py:1493-1515`, `:1542-1555`). A proof for epoch `e` cannot settle before the boundary of epoch `e + 1`, and the record for `e + 1` is opened before that block's proofs are applied, so the hint structurally never contains epoch `e`. `pair()` therefore derives rematches that `check_proof` and `Mempool.add_proof` refuse forever; the game is played, unsettleable and unpaid. The same rule also refuses a second game between one pair inside a single epoch, which `pair()` has no data to avoid either. Verified end to end (Appendix A). |
| M-02 | Medium | Verifier agreement | `verify_win_proof` runs no cooldown rule, because `ProofContext` (`protocol/verification.py:91-119`) carries the roster, quotas and book but no `last_opponent_epoch`. `check_proof` calls `verify_win_proof` (`chain/block.py:791`) and then adds the cooldown itself, so the two disagree by construction: the same proof is a `VerifiedProof` to a light client and a `MempoolError` to a node. Appendix A pins the three-way disagreement (`verify_win_proof` OK, `Mempool.add_proof` `MempoolError`, `check_proof` `BlockValidationError`). |
| L-03 | Low | Documentation | `PROTOCOL.md:1520-1523` claims the hint and the block rule "measure the same window"; they differ by at least one epoch (H-01). `PROTOCOL.md:378-385` (section 7) calls the recent opponent a **soft** constraint whose violation "is accepted if no swap exists", while section 12.2 and `check_proof` enforce it as a **hard** consensus rule -- and `verify_win_proof` calls `verify_pairing` (`verification.py:308`) to demand the *derived* matchup, so a legal soft violation is a permanent refusal rather than a preference. |

Severity uses the scale the previous audits use: **High** is "fix before mainnet
genesis, or the chain is wrong"; **Medium** is "a party can be made to misbehave
or to waste resources without breaking consensus"; **Low** is "a real defect
with a narrow trigger"; **Info** is an observation or a documentation mismatch.

H-01 is High on that scale and not because of an exploit -- nobody can steal
anything with it, and no two nodes disagree. It is High because mainnet is the
only network that turns the rule on (`config.py:787`), mainnet has not
launched, and a launch with this in it means miners are paid for a subset of the
games they win with no way for anyone to notice from the outside: the chain is
consistent, the blocks are valid, the proofs simply never arrive.

---

## 2. How the rule is wired today

Six call sites matter. In order of execution:

**1. The snapshot.** `State.open_epoch` runs once per boundary block
(`chain/block.py:1094`) and stamps each member with the opponents it played
inside the window, read from the live counters:

```python
# chain/state.py:1493-1515 (docstring abridged)
def recent_opponents(self, address: str, epoch: int) -> tuple[str, ...]:
    """The opponents ``address`` played inside the cooldown window before ``epoch``.

    The window is the one ``check_proof`` enforces: a game in epoch ``e``
    blocks a rematch until ``epoch - e`` exceeds ``opponent_cooldown``.
    """
    cooldown = self.params.opponent_cooldown
    if cooldown <= 0:
        return ()
    stats = self.miner_stats.get(address)
    if stats is None:
        return ()
    return tuple(
        sorted(
            opponent
            for opponent, last in stats.last_opponent_epoch.items()
            if epoch - last <= cooldown
        )
    )
```

```python
# chain/state.py:1542-1555 (abridged)
recency_on = params.roster_recency_active(height)
...
roster[address] = RosterMember(
    public_key=account.public_key or "",
    engine=account.engine,
    variant=account.variant,
    max_games=quota,
    recent_opponents=(self.recent_opponents(address, epoch) if recency_on else ()),
)
```

The docstring's "the window is the one `check_proof` enforces" is true of the
*arithmetic* and false of the *data*: same formula, different moment.

**2. The counter.** `MinerStats.last_opponent_epoch` is written when a proof is
*applied*, not when a game is played:

```python
# chain/block.py:821-824
for address, delta in ((proof.winner, 1), (proof.loser, 0)):
    stats = work.stats(address)
    stats.games += 1
    stats.wins += delta
    stats.last_opponent_epoch[proof.loser if delta else proof.winner] = proof.epoch
```

**3. The settlement window.** Epoch `e`'s proofs are settleable from
`epoch_end_height(e) + 1`:

```python
# chain/mempool.py:43-56 (abridged)
def _settleable(proof: WinProof, *, height: int, params: NetworkParams) -> bool:
    """Whether a block at ``height`` may settle ``proof`` (PROTOCOL.md 12.2)."""
    ended = epoch_end_height(proof.epoch, params)
    return ended < height <= ended + params.claim_window
```

`epoch_end_height(e) = (e + 1) * epoch_length - 1` (`chain/state.py:70-72`), so
`ended + 1 == epoch_start_height(e + 1)`: **the first height at which epoch `e`'s
proof can settle is the boundary that opens epoch `e + 1`.** That is not a
tuning choice; `check_proof` refuses `proof.epoch >= header.epoch`
(`chain/block.py:717-722`), and the last block of epoch `e` still belongs to
epoch `e`.

**4. The order inside that block.** `connect_block` opens the epoch record
(`block.py:1094`) and only afterwards validates and applies the body
(`block.py:1117` → `apply_block_body`, `:1028-1038`, which calls `check_proof`
then `_apply_proof`). So the snapshot for epoch `e + 1` is taken from a state
that cannot contain *any* settled epoch-`e` proof -- including the ones carried by
the very block that opens the boundary. The record is final for the whole epoch:
nothing re-runs `open_epoch` when a later proof in the same epoch settles.

**5. The relay's pairing.** The matchmaker pairs from the roster it was handed,
which is the epoch record and nothing else:

```python
# miner/matchmaker.py:1046-1055
matchups = pair(
    list(self._roster.values()),
    beacon_bytes,
    network=self.params.network_id,
    epoch=self.beacon.epoch,
    round_number=round_number,
    rounds_per_epoch=self.params.rounds_per_epoch,
    opponent_cooldown=self.params.opponent_cooldown,
)
```

`_roster` is built from the record's `RosterMember.recent_opponents`
(`miner/matchmaker.py:1515-1523`), and `grep -rn miner_stats src/sccp/miner`
returns nothing: the relay has no access to the live counters, only to the
snapshot. `pair()` treats the hint as a **soft** constraint -- it swaps the
second seat with a later candidate when it can and accepts the violation when it
cannot (`protocol/pairing.py:236-256`).

**6. The rule.** `check_proof` re-reads the live counters, at whatever height the
proof is settled (see step 3: at least one epoch after the game):

```python
# chain/block.py:757-766
stats = work.miner_stats.get(proof.winner)
# A zero cooldown disables the rematch rule (test networks run a tiny roster
# that must be able to settle every game it plays; mainnet sets a cooldown).
if stats is not None and params.opponent_cooldown > 0:
    last = stats.last_opponent_epoch.get(opponent)
    if last is not None and proof.epoch - last <= params.opponent_cooldown:
        _fail(
            BlockFailure.PROOFS,
            f"{proof.winner} played {opponent} in epoch {last}; the cooldown is "
            f"{params.opponent_cooldown} epochs",
        )
```

Steps 1 and 6 read the same dictionary at two different moments, and the moments
are chosen so step 1 is always behind: a proof settles *after* the boundary, its
snapshot is taken *at* the boundary, and the snapshot is taken before that
block's proofs are applied. The record's window is therefore always at least one
epoch older than the window `check_proof` measures.

`verify_win_proof` sits between them. `check_proof` calls it at
`chain/block.py:791` with `_proof_context(...)` (`:634-689`), which hands it the
record's `recent_opponents` -- and that is all it can check, because it has no
counters (M-02). Its comment explains why the hint has to travel:

```python
# chain/block.py:651-659
# ``recent_opponents`` travels for the same reason: the
# record carries the cooldown window the roster was opened with, and the
# relay pairs from this very record. Dropping it would make verification
# recompute a pairing the relay never produced, refusing every match the
# cooldown steered away from a rematch (section 7) -- a wasted game turns
# into a block that cannot be settled.
```

That is precisely the invariant H-01 breaks, one layer down: verification and
pairing agree with the record, and the record is out of date by design.

---

## 3. Findings

### 3.1 H-01 -- the cooldown rule reads state the relay's hint cannot contain

**Severity: High.** `chain/block.py:760-766` (live `MinerStats`) against
`chain/state.py:1493-1515, 1542-1555` (boundary snapshot), given
`chain/mempool.py:43-56` and `chain/block.py:717-722` (settlement cannot start
before the next epoch) and `chain/block.py:1094` before `:1112` (the record is
opened before the block's own proofs are applied).

The three readers of the rule, asked about one epoch-4 game:

| Reader | Data it uses | Verdict on the epoch-4 rematch |
| --- | --- | --- |
| `pair()` (`protocol/pairing.py:169`, via `miner/matchmaker.py:1046`) | `RosterMember.recent_opponents` from the epoch-4 record | **pairs the two seats** -- the hint is `()` |
| `verify_win_proof` (`protocol/verification.py:121`, via `chain/block.py:791`) | the same record, through `ProofContext.roster` | **accepts** -- it has no counters, so it cannot see the rule at all (M-02) |
| `Mempool.add_proof` / `check_proof` (`chain/mempool.py:43`, `chain/block.py:760`) | live `miner_stats[winner].last_opponent_epoch` | **rejects, permanently** -- `proof.epoch - last == 1 <= 4` |

Only the first two can be consulted before the game is played, and the third is
the only one that binds. There is no height at which the third changes its mind:
the claim window closes at `epoch_end_height(4) + claim_window`, and the counter
it reads is written when epoch 4's game settles -- which never happens, so the
refusal is stable.

#### 3.1.1 The transcript

Appendix A is the test; this is what it prints on this tree (the two `sccpt1q...`
seats abbreviated to `alice`/`bob`). The setup is DEVNET with
`opponent_cooldown` set to mainnet's `4`, a two-miner roster, and an epoch-3 game
settled at height 4 -- the first height at which it could settle:

```
epoch-3 winner: alice
stats: {'alice': {'bob': 3}, 'bob': {'alice': 3}}

epoch-4 roster hints:          {'alice': (), 'bob': ()}
state.recent_opponents(·, 4):  {'alice': ('bob',), 'bob': ('alice',)}

pair(): {alice, bob}      epoch-3 seats: {alice, bob}
epoch-4 rounds: [frozenset({alice, bob}), frozenset({alice, bob}), frozenset({alice, bob})]

verify_win_proof: OK
mempool: proof rejected: alice played bob in epoch 3; the cooldown is 4 epochs
check_proof: alice played bob in epoch 3; the cooldown is 4 epochs
```

Read the third and fourth lines together. At the tip after height 4 the *live*
state already knows `alice` played `bob` in epoch 3 (`state.recent_opponents(·,
4)` names the opponent), and the epoch-4 record written by that same block says
the window is empty. The snapshot and the counters disagree at the same tip, on
the same object, about the same epoch, one block apart. `pair()` reads the
record, so it derives the rematch; `check_proof` reads the counters, so it
refuses the proof; `verify_win_proof` reads the record's pairing and accepts it.

This is not an artefact of devnet's one-block epochs. It is the ordering in
`connect_block`: `open_epoch` (`:1094`) runs before `_check_body` (`:1112`), and
it must, because the header commits to `record.roster_root` (`:1106-1110`) and
`record.beacon.hash` (`:1100-1105`) before the body can be checked. Any proof
that settles in the boundary block is applied *after* the snapshot that would
have recorded it. On mainnet (`epoch_length=20`) the same thing happens every 20
blocks for every game settled in the boundary block: their results are invisible
to the next epoch's roster, however early in the claim window they arrive.

#### 3.1.2 The same defect inside one epoch

The record is opened once per epoch and never updated, and every round is paired
independently from it (`miner/matchmaker.py:1046-1055`, once per `open_round`).
Nothing in `pair()` can know that the two seats already met in round 0 of the same
epoch:

```
epoch-4 rounds: [frozenset({alice, bob}), frozenset({alice, bob}), frozenset({alice, bob})]
```

With a two-seat roster every round of epoch 4 pairs the same two miners -- the
PoC above derives this for `params.rounds_per_epoch == 3`. The first game can
settle (once epoch 5 opens); the second and third cannot, because when they
settle `last_opponent_epoch[bob] == 4` and `proof.epoch - last == 0 <= cooldown`
for every `cooldown >= 0`. The check at `chain/block.py:761-762` is not even
close here: `0 <= 4` and `0 <= 1` alike. So on a small roster the cooldown
silently caps each pair at one settleable game per epoch while `pair()` keeps
handing them games, and `quotas_for_round` keeps handing out the seat (each
miner's quota is `min(max_games, rounds_per_epoch) - round`, so quota never
prevents the repeat).

The arithmetic is right in both halves; the roster simply has no way to carry "I
already played this seat this epoch", and the rule has no way to forget a game
from two epochs ago once the window has moved on. The cooldown as implemented is
a rule about *settled proofs*; the only hint the relay gets is that rule applied
to the state as of the previous boundary. The two sets differ by every game that
settles in the epoch after the one it was played in -- which is all of them.

#### 3.1.3 Why the relay cannot fix it on its own

The obvious mitigation -- have the relay avoid seats it has already paired, or
seats the live counters name -- runs into `verify_pairing`
(`protocol/pairing.py:275`, called from `verify_win_proof` at
`verification.py:308`). That function re-derives the round's matchups from
`(roster, beacon, round_number)` and demands the proof carry the one it derives.
If the relay steered with information the record does not carry, the steered
matchup would not be the derived one and every proof from the steered round would
be refused by `verify_win_proof` -- trading an unsettleable game for a block that
cannot be built. The hint and the rule have to agree *on data both can see*, and
today they see different data.

There is one relay-only escape for the intra-epoch case: `pair()` may leave a
seat unpaired (an odd miner sits the round out, `PROTOCOL.md:381`), so a relay
could decline to open a round whose derived matchup repeats one it already
opened. That saves the wasted game but forfeits the round's rewards. It is a
mitigation, not a fix.

#### 3.1.4 Blast radius

| Network | `epoch_length` | `rounds_per_epoch` | `claim_window` | `opponent_cooldown` | Effect |
| --- | --- | --- | --- | --- | --- |
| `DEVNET` (`config.py:817-845`) | 1 | 3 | 64 | **0** | Rule disabled; every test chain runs with the cooldown off, which is why the defect has never been exercised. |
| `TESTNET` (`config.py:719-745`) | 5 | 3 | 128 | **0** | Same, deliberately: `config.py:735-737` says "Test networks seat the same small roster over and over; a zero cooldown disables the rematch rule ... Only mainnet enforces a cooldown." |
| `MAINNET` (`config.py:777-800`) | 20 | 5 | 144 | **4** | Every boundary-block settlement is invisible to the next roster; a pair can meet up to 5 times in one epoch with only 1 claimable game on a roster small enough to repeat; the hint is always one epoch short of the rule (3.1.5). |

The comment that turns the rule off on the test networks is also the reason the
defect is invisible: the only network where it matters is the one nobody can run
yet.

#### 3.1.5 What the hint actually contains

It is worth stating the gap exactly, because it is not "the hint is useless" --
it is "the hint is always exactly one epoch behind, and the epoch it misses is the
one just played".

Let a game be *played* in epoch `g`. It can settle from the first block of epoch
`g + 1` and must settle by `epoch_end_height(g) + claim_window`. `_apply_proof`
records `last_opponent_epoch[...] = g` whenever it settles, so the counter is
keyed by the game's epoch, not the settling block's. The record for epoch `E` is
stamped at epoch `E`'s first block, from the state as it stood at `E - 1`'s last
block, with the test `E - last <= cooldown`:

| Game's epoch | Settles during | In the epoch-`E` snapshot? |
| --- | --- | --- |
| `E` | `E + 1` or later | Never -- `E - E = 0 <= cooldown`, but it cannot have settled yet. |
| `E - 1` | `E` (from the boundary block on) | **No** -- `E - (E-1) = 1 <= cooldown`, but the snapshot precedes every settlement of epoch `E - 1`'s games, including the ones in the boundary block itself. |
| `E - 2` | `E - 1`, or later in `E` | Only if it settled during `E - 1`. A prompt claim is visible; one that lands after the boundary of `E` is not. |
| `E - 3`, `E - 4` | ... | Yes, for the same reason, subject to the same "did it land before the boundary" caveat. |

So the hint covers `E - 2 ... E - 4` for a prompt relay and `E - 1` never. The
rule, at the settlement height (epoch `S`), rejects opponents whose last game was
in `S - cooldown ... S`. The one epoch the hint cannot express is the immediately
preceding one -- which is exactly the rematch a cooldown exists to prevent, and
exactly the one the PoC produces.

#### 3.1.6 What a fix looks like

The invariant to restore is: **the cooldown a proof is judged by is the cooldown
the pairing was derived from.** Anything else strands games. Two coherent designs
meet it.

**A. Make the record the single source of truth (small).** Move the cooldown test
out of `check_proof` and into `verify_win_proof`, where the roster -- hint
included -- already is, and delete `chain/block.py:757-766`:

```python
# protocol/verification.py, next to the roster check (~:289-308), and delete
# chain/block.py:757-766.
entry = context.roster.get(proof.winner)
if (
    entry is not None
    and context.params.opponent_cooldown > 0
    and proof.loser in entry.recent_opponents
):
    _fail(
        ProofFailure.PAIRING,
        f"{proof.winner} played {proof.loser} inside the "
        f"{context.params.opponent_cooldown}-epoch cooldown this epoch's roster carries",
    )
```

Checking the winner only is enough: `_apply_proof` writes the pair into both
maps (`chain/block.py:821-824`), so the relation is symmetric, and the record's
hint is symmetric too. What this buys:

- `pair()`, `verify_win_proof` and consensus all read one tuple -- the one the
  relayer already saw when it produced the matchup -- so no legal pairing can be
  stranded, and M-02 disappears with it (the check lands in the verifier).
- The soft constraint in section 7 becomes soft in practice: the "accepted if no
  swap exists" case now settles, which is what that sentence promises.
- Cost: the rule weakens to "no rematch with anyone the boundary snapshot
  already lists". A pair may meet twice in one epoch (3.1.2) and settle both, and
  the immediately preceding epoch is not covered (3.1.5). If the relay also
  declines to open a round whose derived matchup repeats one it already opened
  (3.1.3), the intra-epoch hole closes at the cost of the round.
- Cost: it *relaxes* consensus, so nodes running the old rule reject proofs the
  new rule accepts. Ship it behind an activation height, the way
  `roster_recency_height` gates the hint (`config.py:562-576`), or from genesis
  -- mainnet has not launched, but the testnets have histories that replay.

**B. Make the record carry the whole window (bigger).** Keep the strict rule and
give the relay the data: `EpochRecord` gains the pairs already settled in this
epoch, `_apply_proof` adds to it, and `recent_opponents` becomes an accessor over
"snapshot ∪ settled-this-epoch". That closes 3.1.2 without weakening anything and
keeps `verify_pairing`'s "the derived matchup" contract, since every party can
recompute the set from the block's own history. It still leaves the
previous-epoch hole of 3.1.5 open (the record is opened before those games
settle, and no rule can move that), so the cross-epoch rematch would have to be
permitted by the rule as well -- i.e. B still needs the relaxation of A for
`E - 1`, and then it is A plus extra state. Worth it only if same-epoch repeats
are considered a real risk; they cost rewards, not safety.

Recommendation: **A now**, shipped at an activation height, with a relay that
declines repeated rounds (3.1.3) to recover the intra-epoch property; revisit B if
opponent diversity turns out to matter for the engine's economy. The invariant
worth pinning in the suite is one line, and it needs no chain: *every matchup
`pair()` derives for a roster must pass the cooldown test the block applies to
it*. Today `tests/unit/test_pairing.py` and `tests/unit/test_chain_mempool.py`
each test their own half against hand-built hints, which is why they are green
(Section 4).

### 3.2 M-02 -- the offline verifier has no cooldown rule, so two honest parties disagree

**Severity: Medium.** `protocol/verification.py:91-119` (`ProofContext`),
`:121` (`verify_win_proof`), `chain/block.py:791` and `:760-766`,
`cli/verify.py:105`.

`check_proof` is `verify_win_proof` plus a handful of chain rules: the roster and
pairing are in the verifier, the cooldown is not. `ProofContext` carries
`params`, `beacon`, `roster` (with `recent_opponents`), `public_keys`, `book`,
`quotas`, `availability`, `drand_verifier`, `expected_drand_round`,
`seen_game_hashes`, `seen_proof_ids` and `variants` -- everything the cooldown
needs *except* the counters. `last_opponent_epoch` is not on the list, and the
context document (`context_from_document`, `:483-548`) has no field for it
either.

The consequence is a verifier that says one thing and a chain that says another
about the same bytes:

- `sccp verify proof --context ctx.json` (`cli/verify.py:105`) prints the proof
  and exits 0 for the epoch-4 rematch in Appendix A.
- A node's `Mempool.add_proof` raises `MempoolError`, and `check_proof` raises
  `BlockValidationError`, for the same proof with the same context document.
- The wallet's tab (`src/web/src/lib/verify.ts`) runs an even smaller subset --
  `VerifyContext` (`verify.ts:50-58`) has `params`, `beacon` and `publicKeys`
  and no roster at all, so it cannot check membership, quotas *or* pairing, let
  alone the cooldown -- and `Play.tsx:607` displays its verdict next to the
  submit button. `src/web/src/types.ts:708` does carry `recent_opponents` in the
  roster view, so the data is on the wire; the verifier just does not take it.

This is the same disagreement the companion audit found one layer up: there, the
full node and the light client computed the retarget from different windows
(`docs/audits/CODE_REVIEW_12_3_26.md`, H-01 -- the node never retargets on
mainnet, the light client does). Here it is one implementation and one omission,
and the omission is on the side users can run. An offline verifier that cannot
express a consensus rule is not wrong to accept the proof; it is wrong to be the
only opinion a user is shown.

Fix: option A of 3.1.6 puts the rule inside `verify_win_proof`, and then
`sccp verify proof` inherits it with no document change, because
`context_from_document:540-548` already parses `recent_opponents` into the
`RosterEntry`. The wallet tab would need the roster added to `VerifyContext` and
the same three-line test; until then its verdict should say which rules it ran
(it already reports skips for the two signature rules, `verify.ts:56-57`), so
the cooldown should join them rather than be silently absent.

### 3.3 L-03 -- the documentation describes a rule the code does not have

**Severity: Low.** `docs/design/PROTOCOL.md:1520-1523` against
`chain/block.py:760-766` and `chain/state.py:1493-1515`.

Two of these sentences are wrong and one is right -- and the right one is worth
copying. Items 1 and 2 should change whichever way H-01 is fixed:

1. `PROTOCOL.md:1520-1523` -- "the winner's `MinerStats.last_opponent_epoch`
   decides both the roster's `recent_opponents` and this rejection, so a relay
   reading the roster and a block checking the proof measure the same window."
   The two readings are one boundary apart *by construction* (3.1.5); the
   sentence should say which of the two the rule follows -- today, the live one,
   and the hint is advisory and one epoch stale.
2. `PROTOCOL.md:378-385` (section 7) -- a recent opponent is a **soft**
   constraint, "the violation is accepted if no swap exists". Under 12.2 as
   written, an accepted violation is a permanently refused proof, so the two
   sections contradict each other; the fix should make section 7's promise true
   (3.1.6 A) rather than soften section 12.2's wording.
3. `PROTOCOL.md:390-391` -- "`roster_recency_height` names the first boundary
   that fills it; `None`, what every chain launched by this tree carries, means
   every epoch." Accurate, and the pattern to reuse for the activation height of
   whatever H-01 fix ships (`config.py:562-576`).

Section 12.2 should also say what happens to a game whose proof is refused for
the cooldown: today, nothing -- there is no expiry that returns the game to the
roster, and the seat's quota is spent either way. That silence is what makes H-01
a reward loss rather than a delay.

---

## 4. Why the suite is green

Eleven tests touch the cooldown, and each of them tests one side of the
disagreement in isolation. Only one builds a chain
(`test_a_rematch_needs_a_cooldown_above_zero`), and it hand-writes the counters
into a copied state rather than settling a proof, so not one of them ever
settles a proof across a boundary. `build_signed_match`
(`tests/conftest.py:364-375`) takes an `opponent_cooldown` argument and feeds it
to its own `pair()` (`:384-392`), and `signed_match_builder` (`:450`) wraps it,
so any of them can turn the rule on for one fixture and never see it again.

| Test | What it actually pins | Why it cannot catch H-01 |
| --- | --- | --- |
| `tests/unit/test_chain_state.py::test_open_epoch_carries_the_cooldown_window` (`:216`) | `state.stats(alice).last_opponent_epoch = {...}` then `open_epoch`; asserts the record's hint lists the opponents inside the window. Its docstring states the thesis outright: "the hint the relay sees and the rule the block applies cannot drift apart" | Its last line asserts `state.recent_opponents(alice, epoch) == record.roster[alice].recent_opponents` (`:235`) -- evaluated at the moment of opening, when the two are equal by definition. It never re-reads after a proof settles, which is the only interesting moment. |
| `tests/unit/test_chain_state.py::test_a_zero_cooldown_records_no_window` (`:238`), `::test_the_cooldown_window_switches_on_at_the_height_its_upgrade_names` (`:257`), `::test_the_cooldown_window_does_not_move_the_roster_root` (`:282`), `::test_a_snapshot_keeps_the_cooldown_window` (`:309`) | The off switch, the activation height, `roster_root` invariance, snapshot round trip | All are properties of the snapshot alone. |
| `tests/unit/test_pairing.py::test_recent_opponents_are_a_soft_constraint` (`:177`) | With `opponent_cooldown=1` and a hint, `pair()` steers; with `0` it does not | Hand-built hints, four seats, no chain, no rule. It cannot see what the *rule* would do with the matchup it derives. |
| `tests/unit/test_verification.py::test_a_cooldown_hint_the_verifier_cannot_see_is_refused` (`:271`) | A proof built from a hinted roster verifies; the same proof against a hint-less roster is refused `ProofFailure.PAIRING` | Pins `verify_pairing`'s "the derived matchup" contract -- the very thing that stops the relay from steering around the bug (3.1.3) -- and says nothing about the cooldown, since the verifier has none. |
| `tests/unit/test_chain_mempool.py::test_a_proof_settles_against_the_cooldown_window_the_record_carries` (`:360`) | Admission accepts a hinted match and refuses the same proof against a hint-less record | `_hinted_epoch_state` (`:323-357`) creates a state with **no `miner_stats` at all**, so `chain/block.py:757` (`stats = work.miner_stats.get(...)`) is `None` and the cooldown branch is skipped. The test's docstring promises "the difference between a settled game and a block that can never carry the proof"; what it actually shows is the pairing rule. |
| `tests/unit/test_chain_mempool.py::test_a_rematch_needs_a_cooldown_above_zero` (`:433`) | Injecting `MinerStats(last_opponent_epoch={loser: epoch})` and `opponent_cooldown=1` makes admission refuse | This is the live-side half, and it is correct. But its tip state is a devnet chain whose record has empty hints, so it describes the opposite world from the test above. The two are green together because nothing asks them to agree. |
| `tests/unit/test_epoch_follower.py::test_a_chain_roster_carries_the_cooldown_window` (`:297`), `tests/unit/test_config.py::test_only_mainnet_enforces_the_opponent_cooldown` (`:263`) | The hint survives `relay_config_from_chain` → `Matchmaker.from_document`; only mainnet sets a non-zero cooldown | Transport and configuration. The last one is also the reason the rest of the suite runs with the rule disabled. |

The pair of mempool tests is the whole story in miniature: one hands the rule a
record with a hint and no counters, the other hands it counters and no hint, and
both pass. A chain hands it a record with a hint *and* counters that disagree
with it. That case exists in no test, and the PoC in Appendix A is what it looks
like.

---

## 5. Reproducing

Everything runs from the repository root with the project's virtualenv
(`.venv/`, Python 3.13). Plain `ruff`/`mypy`/`python` work too when it is active;
the explicit path is used here so the commands are unambiguous.

```bash
# Baseline -- green before and after this audit, no file changed.
.venv/bin/ruff check src tests        # All checks passed!
.venv/bin/ruff format --check src tests   # 220 files already formatted
.venv/bin/mypy src                    # Success: no issues found in 102 source files
.venv/bin/python -m pytest            # 1779 passed, 12 deselected, 1 warning, exit 0

# The PoC. It is not committed: copy Appendix A to
# tests/unit/test_poc_cooldown.py, run it, delete it.
.venv/bin/python -m pytest tests/unit/test_poc_cooldown.py -s -o addopts=''
```

Expected for the last command: `1 passed`, and on stdout the block of Section
3.1.1 -- the empty epoch-4 hints beside the non-empty `state.recent_opponents`,
`pair()` returning the epoch-3 seats, three identical epoch-4 rounds,
`verify_win_proof: OK`, and the two refusals. The file is not in the tree at the
time of writing (`git status` is clean apart from this report).

Two notes on the invocations, both learned the hard way:

- **Do not add `-q` to the baseline.** `pyproject.toml:104` already sets
  `addopts = "-ra -q -m 'not engine and not adversarial and not slow and not
  network and not container'"`, so `pytest -q` is `-qq`, which suppresses the
  summary line entirely: the run exits 0 with no count in the log. That is why
  the commands above are bare and why the PoC run overrides `addopts` instead --
  `-o addopts=''` drops the marker filter too, which is harmless for a single
  explicitly named file that uses the mock engine.
- The 12 deselected tests are `engine`, `adversarial`, `slow`, `network` and
  `container`; none of them touch the cooldown.

The PoC builds its own network rather than using a shipped one: `DEVNET` with
`opponent_cooldown` set to `4` (mainnet's value), `min_plies` lowered to `1`, and
a five-line opening book of scholar's-mate prefixes so that consecutive games from
the same two seats have different `game_hash`es (a repeat of the same game is
refused as a duplicate before the cooldown is ever consulted --
`chain/block.py:744-747`). This is the whole trick: without distinct games the
second settle is refused for the wrong reason, which is probably why the
interaction was never noticed.

---

## 6. What to do first

1. **H-01 before mainnet genesis, or launch with `opponent_cooldown=0`.** The
   rule as written cannot be steered: the hint is always one epoch behind the
   thing it must predict (3.1.5). Shipping it enabled means a silent tax on
   winners. If the fix cannot land before a launch, zero the parameter at genesis
   and turn it on at the activation height of the fix -- a config change is
   cheaper than a fork, and `test_only_mainnet_enforces_the_opponent_cooldown`
   (`tests/unit/test_config.py:263`) already asserts the values.
2. **Fix it the way 3.1.6 A describes** -- one test in `verify_win_proof`, delete
   the live check -- behind an activation height modelled on
   `roster_recency_height`. Then M-02 is fixed for free for `sccp verify proof`.
   The tests that should exist afterwards, in the shapes the suite already uses:
   - `test_pairing.py`: for a small roster and `opponent_cooldown in (1, 2, 4)`,
     every matchup `pair()` derives passes the cooldown test `verify_win_proof`
     applies to it. No chain needed; this is the invariant.
   - `test_chain_mempool.py`: the PoC's body, reduced -- settle epoch 3, open
     epoch 4, assert the epoch-4 hint and `state.recent_opponents(·, 4)` agree,
     or assert the proof settles. Today they cannot both be true.
   - `test_chain_state.py:216`: re-read `recent_opponents` *after* applying a
     proof rather than only at open time, or delete the last assertion line,
     which is tautological.
3. **Then L-03**: rewrite `PROTOCOL.md:1515-1523` and 12.2 to name the window the
   code enforces, and make section 7's "soft constraint" sentence true.
4. **Optional, lower value**: the wallet tab (`src/web/src/lib/verify.ts`) could
   take the roster in `VerifyContext` and run the same rule; until then it should
   report the cooldown as a skip like it does for the two signature rules, so a
   user is not shown a clean table that omits a rule the node enforces.

---

## 7. Resolution (`sccp 0.59.0`)

All three findings were still live at `9cb8d18` and are fixed in `0.59.0`.

**H-01 and M-02 are one change.** `chain/block.py: check_proof` no longer reads
`MinerStats.last_opponent_epoch`: the branch is deleted, and the window is
measured once, on the epoch record's roster. The invariant is 3.1.6's own
sentence -- *the cooldown a proof is judged by is the cooldown the pairing was
derived from* -- and the recomputation that already existed meets it:
`verify_win_proof` calls `verify_pairing` with `params.opponent_cooldown`
(`protocol/verification.py:335-342`), which re-derives the round from the roster,
hint included. A proof for a rematch the hint steered away from is refused as
`pairing`; a proof for a rematch the round could not avoid is accepted, which is
what section 7 promises. Because the rule now lives in the verifier, `sccp verify
proof` and a node give the same verdict: M-02 is not a second patch, it is this
one.

**Why 3.1.6 A's sketch was not used.** It tested
`proof.loser in entry.recent_opponents` in `verify_win_proof`. On a two-seat
roster the hint lists the opponent and `pair()` has no swap, so that test refuses
the only matchup the record can produce: the game is stranded exactly as before,
one epoch later, on the smallest rosters -- a fresh devnet, the `--on-chain` demo,
and any mainnet epoch with two eligible miners. Its own bullet, "the 'accepted if
no swap exists' case now settles", cannot be true of it. Judging the *derived
pairing* has no such case: `pair()` returns only matchups the verifier accepts, so
no roster can emit a proof the chain refuses.

**Cost, stated plainly.** The window is the boundary snapshot, so it does not
cover the epoch the record was opened in (3.1.5) and it is soft where no swap
exists. That is weaker than `PROTOCOL.md` claimed and weaker than `check_proof`
enforced; what changes is that it is a rule a relay can read and a verifier can
reproduce, instead of a refusal nothing could predict. 3.1.6 B -- a record that
also carries the epoch's settled pairs -- cannot close the cross-epoch hole,
because a record is opened before those games settle, and it needs this
relaxation for `E - 1` anyway.

**L-03.** Sections 7 and 12.2 of `PROTOCOL.md` now say the rule is the pairing's,
name the blind spot, and drop the "measure the same window" sentence;
`WHITEPAPER.md` 10.1/12.4/16.3 and `THREAT_MODEL.md` say the same where they made
the same claim, and `State.recent_opponents`'s docstring no longer points at
`check_proof`.

**Tests.** `tests/unit/test_chain_cooldown.py::
test_a_rematch_the_record_cannot_avoid_settles` is Appendix A's PoC inverted: the
same setup, settling the epoch-4 rematch in a block instead of pinning two
refusals. `test_chain_mempool.py::test_a_cooldown_reads_the_roster_not_the_live
_counters` pins that injected counters no longer decide anything (it replaces
`test_a_rematch_needs_a_cooldown_above_zero`, which asserted the bug),
`test_verification.py::test_a_rematch_the_window_cannot_avoid_still_verifies`
pins the two-seat case the sketch would have broken, and
`::test_a_rematch_the_hint_steers_away_from_names_the_cooldown` pins the refusal
message, which now names the cooldown instead of the generic pairing text.

Re-validated at 0.59.0: `ruff check src tests` clean, `ruff format --check` 219
files, `mypy src` clean (101 files), `pytest` 1768 passed, 12 deselected. The
counts differ from section 5 because 0.58.0 deleted `tests/unit/test_provenance.py`.

---

## Appendix A -- the proof of concept

Saved as `tests/unit/test_poc_cooldown.py`, run as in Section 5, then deleted: it
is a demonstration, not a regression test, and its final four assertions pin the
*bug* (an empty hint, a rematch, two refusals) rather than the intended
behaviour. The version below is the one that produced Section 3.1.1, after
`ruff format`. On `0.58.0` and later it needs one edit to run: `build_register`
no longer takes `endpoint`, because that release removed the field from the
registration (`build_register(accounts[name].keypair, engine="mock-v1")`). The
regression test that replaced it, `tests/unit/test_chain_cooldown.py`, carries
that edit and the inverted assertions.

```python
"""Temporary PoC for the opponent-cooldown inconsistency (audit 12-3-26)."""

from __future__ import annotations

from pathlib import Path

import pytest

from sccp.chain.block import check_proof
from sccp.chain.chain import Chain
from sccp.chain.genesis import faucet_keypair, load_genesis
from sccp.chain.mempool import Mempool
from sccp.chess.openings import books_from_document
from sccp.config import DEVNET, NetworkParams
from sccp.errors import BlockValidationError, MempoolError
from sccp.protocol.models import BlockHeader
from sccp.protocol.pairing import RosterEntry, pair
from sccp.protocol.verification import verify_win_proof
from sccp.wallet.service import WalletService

GENESIS_DIR = Path(__file__).resolve().parents[2] / "genesis"

# Five scholar's-mate prefixes: the fixture's mate works from each of them, but
# every line is a different game, so two settles of the same roster do not
# collide on ``game_hash``.
LINES = [
    ["e4", "e5", "Bc4", "Bc5"],
    ["e4", "e5", "Bc4", "Nc6"],
    ["e4", "e5", "Bc4", "d6"],
    ["e4", "e5", "Bc4", "Be7"],
    ["e4", "e5", "Bc4", "h6"],
]


def _cooldown_params(cooldown: int) -> NetworkParams:
    document = DEVNET.model_dump()
    document["min_plies"] = 1
    document["variants"] = [{**variant, "min_plies": 1} for variant in document["variants"]]
    document["opponent_cooldown"] = cooldown
    return NetworkParams.model_validate(document)


def _book(params: NetworkParams):
    books = books_from_document(
        {
            "format": 1,
            "books": {
                params.book_version: {
                    "lines": [
                        {"name": f"Line {index}", "moves": moves}
                        for index, moves in enumerate(LINES)
                    ]
                }
            },
        }
    )
    return books[params.book_version]


def test_cooldown_blocks_a_legal_pairing(mine_block, chain_match, protocol_accounts, miner_keys):
    params = _cooldown_params(4)
    block, state = load_genesis(GENESIS_DIR / "devnet.json", params)
    chain = Chain(params=params, genesis_block=block, genesis_state=state, book=_book(params))
    accounts = protocol_accounts
    names = ("alice", "bob")
    faucet = faucet_keypair("devnet")
    funding = 100 * 100_000_000
    secrets3 = {"alice": "11" * 32, "bob": "22" * 32}
    secrets4 = {"alice": "33" * 32, "bob": "44" * 32}

    pool = Mempool(params=params, tip_state=chain.state, book=chain.book)
    for name in names:
        pool.add_transaction(
            WalletService(params, pool.projection).build_transfer(
                faucet, accounts[name].address, funding
            )
        )
    for name in names:
        pool.add_transaction(
            WalletService(params, pool.projection).build_register(
                accounts[name].keypair, endpoint=f"tcp://{name}.test", engine="mock-v1"
            )
        )
    for name in names:
        pool.add_transaction(
            WalletService(params, pool.projection).build_availability(
                accounts[name].keypair,
                nonce_secret=secrets3[name],
                max_games=params.rounds_per_epoch,
            )
        )
    mine_block(chain, accounts["carol"].keypair, mempool=pool)  # height 1

    pool = Mempool(params=params, tip_state=chain.state, book=chain.book)
    for name in names:
        pool.add_transaction(
            WalletService(params, pool.projection).build_reveal(
                accounts[name].keypair, secrets3[name]
            )
        )
    for name in names:
        pool.add_transaction(
            WalletService(params, pool.projection).build_availability(
                accounts[name].keypair,
                nonce_secret=secrets4[name],
                max_games=params.rounds_per_epoch,
            )
        )
    mine_block(chain, accounts["carol"].keypair, mempool=pool)  # height 2

    pool = Mempool(params=params, tip_state=chain.state, book=chain.book)
    for name in names:
        pool.add_transaction(
            WalletService(params, pool.projection).build_reveal(
                accounts[name].keypair, secrets4[name]
            )
        )
    mine_block(chain, accounts["carol"].keypair, mempool=pool)  # height 3: epoch 3 opens

    match3 = chain_match(chain, epoch=3)
    mine_block(chain, miner_keys[match3.proof.winner], proofs=[match3.proof])  # height 4
    assert chain.state.miner_stats, "the epoch-3 proof settled"
    print("\nepoch-3 winner:", match3.proof.winner)
    print(
        "stats:",
        {address: s.last_opponent_epoch for address, s in chain.state.miner_stats.items()},
    )

    record4 = chain.state.epochs[4]
    print(
        "epoch-4 roster hints:",
        {address: m.recent_opponents for address, m in record4.roster.items()},
    )
    print(
        "state.recent_opponents:",
        {address: chain.state.recent_opponents(address, 4) for address in record4.roster},
    )

    # (0) The relay's own pairing function returns the rematch: the epoch-4 hint
    # is empty (no epoch-3 proof had settled when the roster was opened), and a
    # two-miner roster has no swap that could avoid the soft violation, so
    # ``pair`` accepts it.
    entries = [
        RosterEntry(
            address=address,
            max_games=member.max_games,
            recent_opponents=member.recent_opponents,
            variant=member.variant,
        )
        for address, member in record4.roster.items()
    ]
    assert entries, "epoch 4 has a roster"
    assert all(entry.recent_opponents == () for entry in entries), (
        "the epoch-4 hint is empty although epoch 3 just settled"
    )
    pairings = pair(
        entries,
        bytes.fromhex(record4.beacon.hash),
        network=params.network_id,
        epoch=4,
        round_number=0,
        rounds_per_epoch=params.rounds_per_epoch,
        opponent_cooldown=params.opponent_cooldown,
    )
    assert pairings, "the epoch-4 roster pairs round 0"
    paired = {pairings[0].white, pairings[0].black}
    print("pair():", paired, "epoch-3 seats:", {match3.proof.winner, match3.proof.loser})
    assert paired == {match3.proof.winner, match3.proof.loser}, "pair() returns the rematch"

    # (0b) Nothing stops the same two miners meeting more than once inside one
    # epoch either: every round is paired independently from the same roster.
    seats_per_round = []
    for round_number in range(params.rounds_per_epoch):
        round_pairings = pair(
            entries,
            bytes.fromhex(record4.beacon.hash),
            network=params.network_id,
            epoch=4,
            round_number=round_number,
            rounds_per_epoch=params.rounds_per_epoch,
            opponent_cooldown=params.opponent_cooldown,
        )
        for matchup in round_pairings:
            seats_per_round.append(frozenset((matchup.white, matchup.black)))
    print("epoch-4 rounds:", seats_per_round)
    assert len(seats_per_round) == params.rounds_per_epoch, "every round pairs"
    assert len(set(seats_per_round)) < len(seats_per_round), "a pair meets twice in epoch 4"

    match4 = None
    for round_number in range(params.rounds_per_epoch):
        candidate = chain_match(chain, epoch=4, round_number=round_number)
        if candidate.proof.game_hash != match3.proof.game_hash:
            match4 = candidate
            break
    assert match4 is not None, "every epoch-4 round replays the epoch-3 game"
    # (1) The offline verifier accepts the proof the relay produced for epoch 4.
    verify_win_proof(match4.proof, match4.context)
    print("verify_win_proof: OK")

    # (2) Mempool admission refuses it.
    pool = Mempool(params=params, tip_state=chain.state, book=chain.book)
    with pytest.raises(MempoolError) as mempool_error:
        pool.add_proof(match4.proof)
    print("mempool:", mempool_error.value)

    # (3) So does consensus, via check_proof.
    header = BlockHeader(
        version=1,
        network=params.network_id,
        height=chain.state.height + 1,
        prev_hash=chain.state.tip_hash,
        merkle_root="00" * 32,
        state_root="00" * 32,
        roster_root=record4.roster_root,
        timestamp=chain.state.timestamps[-1] + 1,
        epoch=(chain.state.height + 1) // params.epoch_length,
        beacon_hash=record4.beacon.hash if record4.beacon else "00" * 32,
        wins_required=params.wins_required,
        seal_bits=params.seal_bits,
        seal_nonce=0,
        miner=match4.proof.winner,
    )
    with pytest.raises(BlockValidationError) as block_error:
        check_proof(
            chain.state,
            params,
            header,
            match4.proof,
            opponents=frozenset(),
            game_hashes=chain.state.known_game_hashes(),
            proof_ids=chain.state.known_proof_ids(),
            book=chain.book,
        )
    print("check_proof:", block_error.value)
```

---

## Appendix B -- what was read, and what was checked and found clean

Read in full, with the question each file was read to answer:

| File | Read for |
| --- | --- |
| `src/sccp/chain/state.py` | `recent_opponents` (`:1493-1515`), `open_epoch` (`:1517-1573`) and the hint fill (`:1542`, `:1555`), `roster_root_of` (`:1336-1351`), `roster_recency_active` wiring |
| `src/sccp/chain/block.py` | `connect_block`'s ordering (`:1094` opens the record, `:1117` applies the body), the epoch/claim-window gates (`:717-722`, `:749-756`), `_proof_context` (`:634-689`, hint at `:665`), `check_proof`'s cooldown branch (`:757-767`), `verify_win_proof` call (`:791`), `_apply_proof`'s counter write (`:820-824`) |
| `src/sccp/chain/mempool.py` | `add_proof` (`:308`) → `_check_proof` (`:314`) → `check_proof` (`:359`), and the wording of the error a miner sees |
| `src/sccp/protocol/pairing.py` | `pair()`, the soft-violation swap, `pairing_score` |
| `src/sccp/protocol/verification.py` | `ProofContext` (`:91-119`), `verify_win_proof` (`:121`), `verify_pairing` (`:308`), `context_from_document` (`:483-548`) |
| `src/sccp/miner/matchmaker.py` | Whether the relay could re-read `recent_opponents` after a boundary; whether it caches the roster (`:1046-1055`) |
| `src/sccp/miner/epoch_follower.py` | `relay_config_from_chain` (`:40`) → `relay_config_from_epoch` (`:73`), which copies `recent_opponents` into the relay document (`:123`) -- the path that carries the hint from a chain to the relay |
| `src/sccp/cli/verify.py` | What `sccp verify proof` passes into `verify_win_proof` (`:105`) |
| `src/web/src/lib/verify.ts`, `src/web/src/views/Play.tsx`, `src/web/src/types.ts` | The browser mirror: `VerifyContext` (`verify.ts:50-58`), the verdict panel (`Play.tsx:607`), `recent_opponents` on the wire (`types.ts:708`) |
| `src/sccp/config.py` | `opponent_cooldown` per network (`:738` zero for testnet/devnet, `:787` four on mainnet), the upgrade-height pattern (`:562-576`, `:603-611`) |
| `docs/design/PROTOCOL.md` | Sections 7 and 12.2 (`:378-391`, `:1505-1555`) |
| `tests/unit/{test_chain_state,test_pairing,test_verification,test_chain_mempool,test_epoch_follower,test_config}.py` | Section 4 |

Checked and found **correct**, so nothing is reported against them:

- The boundary arithmetic itself (`chain/state.py:70-72` for `epoch_end_height`,
  `chain/mempool.py:43-56` for `_settleable`): a proof for epoch `e` is first
  settleable at `epoch_end_height(e) + 1`, one block per boundary, monotone, no
  off-by-one in the claim window.
- The write side of `last_opponent_epoch` (`chain/block.py:820-824`) is
  symmetric: both seats record each other, so the rule cannot be gamed by
  choosing who submits the proof.
- `pairing_score` is deterministic and beacon-seeded, and `pair()` is
  order-independent (it sorts), so two relays given the same roster derive the
  same matchups -- which is what makes `verify_pairing` work at all.
- `roster_root` (`chain/state.py:1336-1351`) commits `public_key`, `max_games`
  and `variant`. It does **not** cover `recent_opponents` -- by design: every
  node re-derives the hint from its own `MinerStats` when it opens the record
  (`:1555`), so there is nothing for a header to attest and
  `test_the_cooldown_window_does_not_move_the_roster_root`
  (`tests/unit/test_chain_state.py:282`) pins that. A relay that served a
  doctored hint would still be caught, because `verify_pairing` re-derives the
  matchup from the roster the block's own state produces
  (`protocol/verification.py:308`). The defect is *when* the hint is computed,
  not whether it is authenticated.
- `verify_win_proof` is not called from any node API handler (searched
  `src/sccp/node/`), so M-02's blast radius is the CLI, the library and the
  wallet tab -- not the P2P path.
- The frontend carries no cooldown logic anywhere: `grep -rin cooldown src/web/src`
  returns nothing. The window travels as `recent_opponents` (`types.ts:708`) and
  no TypeScript file reads it, so there is no third implementation to reconcile.

One thing this report deliberately does not conclude: whether the cooldown is a
good rule at all. The finding is that the relay cannot honour it, not that it
should not exist. Removing the rule would also remove H-01 -- see Section 6,
where that is the recommended interim if mainnet's genesis is close.

---

*End of report.*


