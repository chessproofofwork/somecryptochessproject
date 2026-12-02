# Goal alignment audit — 2026-11-30

| | |
| --- | --- |
| **Auditor** | Cline (AI-assisted review), steered and spot-checked by the project owner |
| **Date** | 2026-11-30 |
| **Target** | commit `1f072e3` (branch `audit-11-30-26`), `sccp 0.51.1` |
| **Scope** | The four goals in `README.md` §1 ("Project goals"), checked against `README.md`, `docs/design/**`, `src/sccp/**`, `genesis/**`, `deploy/**`, `data/seeds.json` and the existing audit reports |
| **Out of scope** | A line-by-line cryptographic or EVM-contract audit; new economic modelling beyond `docs/design/ECONOMICS.md`; a live mainnet (none exists) |
| **Method** | Read the goals and the design documents that qualify them; traced engine admission, draw handling, ratings, finality, premine accounting, relay roster, witness quorum and storage; grep sweeps; baseline unit tests |
| **Baseline** | `.venv/bin/python -m pytest tests/unit/test_version.py tests/unit/test_ratings.py -q` -> 22 passed; `sccp --version` -> `sccp 0.51.1 (protocol v1)` |

This is a *goal alignment* review, not a vulnerability audit. It asks one
question per goal: **does the code and the current deployment actually deliver
the property the README claims?** Severity therefore means alignment severity,
not exploit severity:

- **High** — the headline claim is false or unachievable as written today.
- **Medium** — the goal is only partly met; a material policy, trust or
  measurement gap remains.
- **Low** — the design meets the goal but the wording overstates it, or the
  gap is a known trade-off.
- **Info** — context, or a part that is genuinely aligned.

The short version: the design documents (`WHITEPAPER.md`, `THREAT_MODEL.md`,
`ECONOMICS.md`) are candid about the limits. The new goals are written in the
present tense and are stronger than those documents. Most gaps are policy and
documentation, not hidden consensus bugs. One is structural and is resolved by
narrowing the goal: **draws are never committed to the chain**, so the
"permanent inventory" omits most well-played games; the recorded decision is to
call it a decisive-game archive. The other was structural at audit time: **there
was no finality gadget**, so "permanent" and "secure to hold long term" were
economic claims rather than protocol guarantees. P3 added bonded checkpoints;
the remaining limits are that it is unaudited, has not run on mainnet, and needs
a live bonded quorum to finalise.

---

## 1. Verdict

| Goal | Verdict | One-line reason |
| --- | --- | --- |
| 1. An ongoing engine arena, open to everyone, with miner incentives | **Partially met** | Any UCI binary can run, winners are paid, P0 changed the mainnet policy to "any UCI engine; Stockfish is the default reference engine", and P1 added `--roster-source chain` so the relay admits chain-registered miners without a `relay.json` edit. Engine fingerprints and search limits remain self-declared, the arena has not run on mainnet, the derived rating is decisive-only, and a new miner still needs bond capital. |
| 2. A permanent inventory of well-played games | **Partially met** | Decisive PGNs are archived in block bodies and never pruned, but the goal does not say the archive is decisive-only, quality is not a consensus property, unfinalised tips and testnet resets can still drop games, and mainnet has never run. |
| 3. Completely decentralized and non-custodial | **Partially met** | User keys, the DEX and the HTLC bridge are genuinely non-custodial. "Completely decentralized" is not the current deployment: the seed list, explorer, clock-witness quorum and drand all have operator or external trust edges. P1 split the genesis grant into three tranches and published the policy; the manifest entries are template keys, not final custody, and must be replaced with three custodians' public wallet data before genesis freeze. |
| 4. A secure asset to hold long term | **Not yet met** | The 21,000,000 cap and hybrid post-quantum keys are solid foundations, and P3 added 2/3 bonded-weight checkpoints; the project is still unaudited, has never run mainnet, and its bond/self-play economics are uncalibrated. |

---

## 2. Goal 1 — an open engine arena with miner incentives

> "**An ongoing engine arena, open to everyone.** Closed-source and open-source
> chess engines compete on the same terms against a rotating field, so the
> strongest play - not the strongest vendor - rises. Miners are paid in the
> chain's own coin for winning, which is what makes showing up to play worth
> their compute." (`README.md:90-94`)

### 2.1 What is aligned

- **Any UCI binary can be driven.** `sccp miner run --engine-path` accepts an
  arbitrary executable and `UciEngine.popen` hands it to python-chess
  (`cli/miner.py:180-182`, `chess/engines.py:242`). The profile name is a label,
  not a gate, unless `--require-pinned-engine` is passed.
- **Registration is permissionless and bonded.** `register` is an ordinary
  signed transaction; the bond and registration lifetime are consensus rules
  (`chain/tx.py:502`, `config.py:745-746`).
- **Pairing is not the miner's choice.** The beacon selects the opening and the
  colour draw; both seats sign a certificate (`protocol/pairing.py`,
  `protocol/transcript.py`).
- **The winner is paid, and only the winner can use its proof.** A proof is
  admissible only when `proof.winner == header.miner`, so a proof cannot be
  bought or inserted by somebody else (`chain/block.py: check_proof`,
  `ECONOMICS.md:52-60`).
- **A derived rating exists and cannot be self-assigned.** `ratings.py` replays
  settled proofs with Glicko-2; no block field or route accepts a miner-supplied
  rating (`ratings.py:1-20`, `node/service.py:1108-1214`).

### 2.2 Misalignments

#### A-01 (High) — the stated mainnet policy excludes the closed-source engines the goal promises

`README.md:288` says mainnet allows **"pinned Stockfish builds"**, while the goal
says closed-source and open-source engines compete on the same terms.
`WHITEPAPER.md:732-733` resolves the conflict in the opposite direction:
"consensus does not require a particular engine, and 'pinned Stockfish' is a
target policy rather than a currently enforced rule." `THREAT_MODEL.md:321-323`
then lists "Proprietary or modified engines" as an **explicit non-goal**: engine
builds are identified by SHA-256 but not enforced by consensus.

The code has the same shape. `--require-pinned-engine` is opt-in
(`cli/miner.py:204-213`), and `verify_pinned_engine` reports any profile absent
from `data/engines.json` as unpinned (`chess/engines.py:431-439`);
`open_engine(require_pinned=True)` then refuses to start (`:525-529`). The
`mock` profile is built in; the manifest pins `stockfish-19` and `stockfish-18`.
A closed-source engine has no profile unless an operator adds one.

**Impact.** A miner running a closed-source engine either ignores the documented
mainnet policy (nothing in consensus checks it) or is excluded by it. The goal
and the network table cannot both be true.

**Decision (11/30/26).** The arena is open: any UCI engine, Stockfish as a
bundled default, and the fingerprint as a self-declared label. Delete "pinned
Stockfish builds" from the policy table; keep `--require-pinned-engine` as
optional hardening for a deliberately curated venue, not the public default.

#### A-02 (High) — the shipped relay is a permissioned roster, not an open arena

The relay shipped with the testnet stack matches only addresses listed in its
`relay.json`:

- `miner/matchmaker.py:1474-1541` requires a non-empty `roster` object and maps
  each address to a public key, an engine label and a game quota;
- `_validated_roster` checks that the key derives the address and that the
  engine label is non-empty, not that the engine is admissible
  (`matchmaker.py:689-701`);
- the operator guide is explicit: "The relay only assigns matches to addresses
  in `relay.json`" (`docs/setup/RUN_A_TESTNET_MINER.md:401-403`), followed by
  instructions to hand-edit the roster and restart the relay.

**Impact.** "Open to everyone" requires the relay operator to add the miner, or
the miner to run a separate relay and find opponents. The protocol permits any
relay, and proofs are portable, so this is not censorship of *settlement*; it is
a gate on the shipped *venue*. A permissioned entrance is still a
misalignment with "open to everyone".

**Decision (11/30/26).** The public relay must become permissionless: derive the
roster from chain registrations and availability commitments. Keep `relay.json`
as a static fallback for a deliberately curated private venue, not for the
public relay.

**Resolved in P1 (11/30/26).** `sccp matchmaker run --roster-source chain --node
URL` bootstraps from `/v1/status` and `/v1/epochs/{e}`, and `EpochFollower`
keeps advancing the beacon and roster as the chain opens later epochs
(`miner/epoch_follower.py`). A miner with an engine fingerprint and positive
quota is admitted when its availability epoch opens, with no file edit or relay
restart; `tests/unit/test_epoch_follower.py` covers the no-`relay.json` start.
The Compose `relay` service now sets `--roster-source chain`. The static document
remains a curated fallback, as decided.

#### A-03 (Medium) — "same terms" is not enforced

Three separate things can differ between two miners that the protocol does not
observe:

1. **The engine.** The fingerprint is self-declared. No engine runs during
   validation, and `THREAT_MODEL.md:321-323` says the chain cannot see a
   proprietary or modified build.
2. **The search limit.** `nodes_per_move` defaults from the network
   (`cli/miner.py:359`), but `--nodes-per-move` and `--depth` override it
   (`:214-221`), and `MinerConfig.limit` hands the local value to the engine
   (`miner/engine_miner.py:251-256`). Nothing recomputes or checks it.
3. **The hardware.** A faster machine searches deeper in the same wall-clock
   time even at the same nominal node limit.

`README.md:259` says `nodes_per_move` is pinned "so every miner's expected work
is identical." That is a convention of the reference miner, not a protocol
fact.

**Impact.** A closed-source engine, a stronger machine, or a miner that ignores
the default can search deeper. In an open arena that may be acceptable, but the
goal's "same terms" wording promises equality the protocol does not provide.

**Recommendation.** State "same rules, not same hardware." Verifiable compute
attestation is a research problem, not a current feature; do not claim it.

#### A-04 (Medium) — the arena's rating ignores draws

A `WinProof` requires two distinct seats and a decisive replay
(`protocol/models.py:462-486`; `protocol/verification.py:200-212`, `390-392`).
A draw has no winner, so the engine miner explicitly yields no proof
(`miner/engine_miner.py:145-151`), and the protocol says so
(`PROTOCOL.md:185`, `WHITEPAPER.md:624`). `ratings.py` builds its ledger from
block proofs only (`ratings.py:161-177`). `SettledGame.scores` has a draw branch
(`ratings.py:156`) and the view has a `draws` counter, but no draw ever reaches
a block, so that branch is unreachable in production and `draws` is always zero.

**Impact.** The Glicko-2 view is a **win/loss rating over decisive games only**.
At high level most games are draws, so the rating can rank a strong drawing
engine below a weaker decisive one. The "arena" cannot reflect the majority of
play, and "strongest play rises" is not what the number measures.

**Decision (11/30/26).** Keep the rating decisive-only. Label it a
"decisive-game rating," remove or explicitly document the dead draw branch, and
do not present it as a complete chess rating. Draws are not committed (A-07).

**P2 update (11/30/26).** Done: `SettledGame` rejects draws, `scores` has no
half-point branch, the API's `draws` counters are documented as always zero, and
the explorer labels the record wins/losses.

#### A-05 (Medium) — the miner incentive is unproven and early capital is concentrated

The arithmetic in `ECONOMICS.md` is honest and unflattering at the margin:

- at audit time, mainnet bond 500 ZQWX (`config.py:745`) and genesis grant 4,200
  ZQWX (`README.md:278`, `genesis/mainnet-premine.json`), so at most **8.4
  bonds** existed at height 0;
- `k = 3` over at most 5 games per epoch, so one or two wins pay nothing
  (`ECONOMICS.md:108-115`);
- draws pay nothing (`ECONOMICS.md:165-170`);
- there is no pool payout mechanism, because the coinbase pays one address and
  a pool would be custodial (`ECONOMICS.md:172-178`);
- a persistent self-play pair locks 1,000 ZQWX and can gross about 50 ZQWX per
  200 minutes (~36% per day), repaying the bond in about three days
  (`ECONOMICS.md:125-130`); the document says the bond alone does **not** make
  self-play unattractive (`:132-134`);
- winning is a licence to mint, not a payment: `proof.winner` must equal
  `header.miner`, so a winner that does not produce a block earns nothing
  (`ECONOMICS.md:52-60`).

**Impact.** "Incentivized to participate" is plausible for a strong,
well-capitalized miner; it is not demonstrated for a new entrant. A new miner
must acquire 500 ZQWX before earning, and the only initial source is the
bootstrap grant. The grant holder can seed the first roster, which is a
centralizing bootstrap even though the allocation is public and fixed.

**Recommendation.** Put the bootstrap plan in the goal, not only in the
whitepaper. Calibrate bond and subsidy on the 30-day testnet before claiming the
incentive works; consider whether the first roster should be funded by a
vesting/faucet-like path rather than one key.

**P1 update (11/30/26).** The grant is now 6 bps (12,600 ZQWX) in three 2-bps
tranches, so height 0 has at most **25.2** mainnet bonds rather than 8.4, and
[`../design/BOOTSTRAP.md`](../design/BOOTSTRAP.md) publishes the bootstrap-roster
program. The new-miner capital gate remains: a miner still needs 500 ZQWX plus
fees, and the 30-day soak still has to show whether the incentive works.

#### A-06 (Low) — three anti-collusion sentences overclaim

These are in the same README that contains the goals:

- `README.md:130`: "Engine miner ... none for correctness; it only hurts itself
  by cheating." A self-play pair improves its own return; that is the central
  attack in `README.md:203-227` and `ECONOMICS.md:118-161`.
- `README.md:211`: "Proven equivocation or a successful collusion fraud proof
  slashes it." The quality/challenge layer was removed
  (`PROTOCOL.md:808-870`); there is no collusion or quality slash. The only
  slash transaction is `SLASH_EVIDENCE` for contradictory clock receipts
  (`chain/tx.py:424`, `:1604-1607`; `timeout.py:411-417` explicitly rejects
  proof equivocation), and the only other penalty is the timeout stall slash
  (`chain/timeout.py: apply_stall_slash`). `THREAT_MODEL.md:116-117` says
  self-play is priced, not prevented.
- `README.md:216`: "Refusing to co-sign forfeits the match bond." The bond table
  has no match bond (`BONDS.md:14-22`), and the registration bond is not slashed
  for liveness failures such as withholding a reveal (`BONDS.md:24-29`).

**Impact.** A reader overestimates the anti-collusion enforcement. The honest
summary at `README.md:224-227` is the correct one and should replace the
stronger sentences.

**Recommendation.** Delete or rewrite the three sentences; point to
`THREAT_MODEL.md` and `ECONOMICS.md` for the actual cost model.

---

## 3. Goal 2 — a permanent inventory of well-played games

> "**A permanent inventory of well-played games.** Every settled match is a real,
> timed, legally verified game. The corpus grows with the chain, is public, and
> can be replayed by anyone, so the proof of work leaves behind something worth
> keeping instead of a discarded hash." (`README.md:95-98`)

### 3.1 What is aligned

- **Block bodies are archival.** `chain/storage.py:193-200` prunes only state
  snapshots. Block bodies and the PGNs inside their proofs are never deleted,
  because "a pruned block body cannot be re-served to a peer."
- **Game registries are retained.** `State.proofs` and `State.matches` keep every
  accepted proof and match (`chain/state.py:885-888`), and snapshots include
  them (`:1340-1363`).
- **Games are public and replayable.** A proof carries the PGN, both result
  signatures, the certificate and the commitments; `verify_win_proof` replays
  the game without an engine (`protocol/verification.py`), and the explorer
  shows a game page.
- **The corpus is not a hash dump.** The PGN, clocks and result are preserved;
  the game hash is a canonical commitment, not the only artifact.

### 3.2 Misalignments

#### A-07 (High) — draws finish but never become proofs or archive records

The goal says "every settled match." The protocol says the opposite for draws:

- `README.md:244-248`: "Draws earn no credit and do not produce a proof."
- `PROTOCOL.md:185`: "Draws are valid PGNs but earn nothing; a win proof requires
  a decisive result."
- `WHITEPAPER.md:624`: a draw is "Valid for transcripts, but never for a
  `WinProof`."
- `protocol/models.py:462-486` gives `WinProof` a required `winner`, `loser` and
  `result`; verification insists the winner and loser are different seats and
  that the replayed result names the winner
  (`protocol/verification.py:200-212`, `390-392`).
- `miner/engine_miner.py:145-151` says it explicitly: "a draw has no winner, so
  it yields no proof."

**Impact.** The chain's corpus contains only decisive games. At high level most
games are draws, so the "permanent inventory of well-played games" systematically
omits the best-played ones. A relay may keep draw transcripts in its own store,
but that is an operator-held file, not the chain's permanent record; the winning
proof is the only artifact the protocol makes portable.

**Decision (11/30/26).** Draws are not proofs. Reword Goal 2 to "a permanent
inventory of decisive games," keep any draw transcript off-chain and label it
non-consensus, and do not rate it.

#### A-08 (High) — "well-played" is not a protocol property

The protocol is deliberately explicit that quality is not checked:

- `README.md:686-688`: "Move quality is not checked at all. A proof is valid if
  the game replays; how well it was played never enters validation."
- `PROTOCOL.md:808-870` records that the quality/challenge/panel layer was built,
  exercised and removed; a proof carries no quality field, and no block changes
  because of how well a move was played.
- `THREAT_MODEL.md:116-117`: a weak or deliberately losing engine is not visible
  to the chain; a colluding pair can trade legal wins and is priced by bonds and
  pairing diversity, not caught by a quality verdict.
- `WHITEPAPER.md:732-733`: engine builds are not enforced by consensus.
- `README.md:224-227` is honest: chess PoW proves "a strong engine played a
  legal, previously unseen game against another signing identity", not that the
  two identities are independent or the play was good.

**Impact.** A bonded operator can co-sign a legal 30-ply game with a weak engine
and submit it; the chain stores it. The corpus is "legal, timed, decisive", not
"well-played." Self-play can manufacture legal wins. Quality is an off-chain
judgment, and no consensus rule can make the goal's adjective true.

**Recommendation.** Change the goal to "a permanent inventory of legal, timed,
decisive games" and put the quality signal in an off-chain indexer, exactly as
`PROTOCOL.md` 9.2 recommends. Do not claim quality as a chain property.

#### A-09 (Medium) — permanence is not guaranteed

- `WHITEPAPER.md:1980-1989`: "There is no finality gadget ... A deep reorg is
  possible in principle if an attacker can produce more cumulative work. The
  `reorg_depth` parameter is reserved and not currently enforced."
- `THREAT_MODEL.md:114-115`: the cheap proofless fork is bounded only by seal
  work; "There is no finality gadget and `reorg_depth` is reserved and
  unenforced."
- `IMPLEMENTATION_PLAN.md:90`: the current Compose testnet stack is "a
  deterministic demo that resets on every deploy."
- `THREAT_MODEL.md:326-329`: nothing has been deployed on mainnet.

**Impact.** A game in an orphaned block, or on a testnet that is reset, is not
permanent. The archival storage code is a genuine strength, but "permanent" is
only as strong as the chain's finality and the network's continuity; neither is
guaranteed today.

**Recommendation.** Implement finality/checkpoints (see A-16), or qualify the
goal as "retained by archival nodes for as long as the chain is not reorged or
reset."

#### A-10 (Low) — corpus-growth cost is unmeasured

- `CAPACITY.md:74-80`: "SQLite snapshot growth and the per-block mempool scan are
  cheap at testnet size and unmeasured at mainnet size."
- Since `State.snapshot()` includes every proof and match
  (`state.py:1340-1363`) and block bodies are never pruned, both disk and
  snapshot payload grow with the corpus. At 10-minute blocks and `k = 3`, the
  ceiling is about 432 decisive games per day, or ~157,000 per year.

**Impact.** Not a misalignment today; a long-term operational risk for an
"ever growing" archive. A node that cannot store the corpus stops being an
archival node.

**Recommendation.** Benchmark snapshot and disk growth over the 30-day soak;
publish a retention/archival policy for long-term operators.

---

## 4. Goal 3 — completely decentralized and non-custodial

> "**Completely decentralized and non-custodial.** No operator holds the coins,
> the keys or the game record. Nodes validate the protocol from the public
> record, and the wallet, DEX and ETH bridge settle so that a holder never hands
> custody to a third party." (`README.md:99-102`)

### 4.1 What is aligned

- **User keys are client-side.** The CLI holds an encrypted keyfile and the web
  wallet keeps an encrypted keyfile in IndexedDB; the node never signs for a
  user. The hosted origin now sets a CSP, `X-Frame-Options: DENY` and
  `Referrer-Policy: no-referrer` (`deploy/explorer/nginx.conf:73,114-116`;
  `src/web/src/lib/vault.ts:1-16`).
- **The DEX has no admin key.** A pool is addressed by its asset pair, its fee
  is the network parameter, and integer functions in `chain/dex.py` decide what
  a swap pays (`THREAT_MODEL.md:79-83`).
- **The bridge is HTLC-based.** The SCCP leg holds no Ethereum key; a claim
  needs the beneficiary's hybrid signature and the preimage, and the Ethereum
  contract has no owner, no upgrade path and no way to accept stray ether
  (`THREAT_MODEL.md:84-91`, `:266`).
- **Validation is permissionless.** Any full node can validate every block and
  proof from the public record; no privileged validator set exists.

### 4.2 Misalignments

#### A-11 (High) — "completely decentralized" is not the current deployment

Validation is decentralized in principle, but the shipped way to reach the
network is not:

- **The relay is a roster whitelist.** The shipped relay assigns matches only
  to addresses in `relay.json` (`docs/setup/RUN_A_TESTNET_MINER.md:401-403`;
  `miner/matchmaker.py:1474-1541`). A miner without an entry is not matched by
  the shipped venue.
- **The default seed list is one publisher and one peer.** `data/seeds.json`
  says `"publisher": "SCCP testnet project"` and lists only
  `https://app.proofofchess.com`; `IMPLEMENTATION_PLAN.md:214-217` says the
  bundled list "is curated by one party" and its publisher metadata is not
  authenticated.
- **The explorer is one hosted origin.** `app.proofofchess.com` is the public UI
  and the seed (`IMPLEMENTATION_PLAN.md:68`); it is read-only, but it is a
  single choke point for discovery and for what most users see.
- **The testnet stack resets.** The current Compose stack is "a deterministic
  demo that resets on every deploy" (`IMPLEMENTATION_PLAN.md:90`); it is not a
  persistent public chain.

**Impact.** "Completely" is false today. The protocol's block validation is
decentralized, but discovery, matchmaking and the hosted UI are
single-operator. The goal should describe the intended end state, not the
current one.

**Recommendation.** Reword to "decentralized validation and non-custodial
settlement, with no privileged operator" and list the current operational edges;
or ship multiple independent seed publishers, relays and self-hosting docs
before using the absolute word.

#### A-12 (Medium) — the clock-witness quorum is a key count, not independent operators

- Mainnet requires `clock_witness_quorum = 3` (`config.py:752`), but witness
  registration is permissionless and bond-only (`chain/tx.py:770-783`); nothing
  requires distinct operators, funders, subnets or ASNs.
- The shipped stack runs the relay plus two auditors, all from deterministic
  stack seeds (`deploy/init_testnet_stack.py:53-64`), so one operator can hold
  all three keys.
- `THREAT_MODEL.md:107` admits that "a colluding witness quorum can still
  fabricate a flag"; `BONDS.md:38` says a finalised stall slash takes 10% of
  the flagged seat's bond.

**Impact.** A single operator with three funded identities satisfies the
mainnet quorum. The "trusted for the clock only" residual can become a 10%
bond loss for an honest miner. For goal 3 this is a trusted set; for goal 4 it
is a miner-asset risk.

**Recommendation.** Require witness independence (distinct operator, funder,
subnet and ASN) or cap witnesses per operator; at minimum, document that the
quorum is a key count and not an independence guarantee.

#### A-13 (Medium) — external liveness and observation dependencies

- **drand.** Mainnet requires quicknet (`config.py:758-760`), and
  `THREAT_MODEL.md:287-300` says a genuine outage "delays an epoch boundary
  until the round is published." It is a stall, not a fork, but it is an
  external liveness dependency for a network that calls itself completely
  decentralized.
- **The Ethereum leg.** The bridge observes Ethereum through operator-configured
  JSON-RPC and has no trustless light client (`THREAT_MODEL.md:87-91`,
  `:330-332`). The HTLC timelock and preimage protect custody; the RPC is still
  a trust edge for what the node believes it saw.
- **Upgrades.** There is no on-chain activation height; a consensus change is a
  header-version bump coordinated socially (`UPGRADE.md:15-16`). That is normal
  for many chains, but it is not "no operator decides."

**Impact.** These are liveness/observation trust edges, not custody of user
funds. They still make "completely decentralized" an overstatement.

**Recommendation.** Disclose them; support redundant drand sources and RPC
endpoints; keep the HTLC timelock/preimage as the custody guarantee and do not
claim more than it provides.

#### A-14 (Low) — "no operator holds the coins" versus the premine

At audit time, `genesis/mainnet-premine.json` allocated 2 basis points of ZQWX
(4,200) to one address labelled `sccp-bootstrap`; `PROTOCOL.md:1551-1556` said
the private key was not in the repository but did not name the holder;
`README.md:278` repeated the grant. That was the only source of ZQWX at height 0
and therefore the only initial bond capital (8.4 bonds at 500 ZQWX).

**Impact.** The grant is not a custodian of user funds, but it is an
operator-held coin allocation. The goal's absolute wording ("No operator holds
the coins") is false at genesis, and the grant holder can seed the first roster.

**Recommendation.** Publish the beneficiary/control and a vesting or
renunciation plan in the goal or the genesis docs; consider a public lockup or
a published disbursement schedule. If the grant is intentionally centralized
bootstrap capital, say so.

**P1 update (11/30/26).** The grant is now **6 bps (12,600 ZQWX)** in three
2-bps (4,200 ZQWX) tranches. The committed manifest entries are **template
keys**, not final custody: they exist to rehearse the split and pin the total.
The operator intends to recruit two more people, have all three custodians create
their own mainnet wallets, and replace each address/public key in the manifest
before launch. The handoff procedure, minimum bootstrap program, no-pre-sale rule
and renunciation paths are in [`../design/BOOTSTRAP.md`](../design/BOOTSTRAP.md).
Until the final keys replace the templates and a new genesis hash is published,
this finding remains open. The improvement is a three-way allocation and a
written handoff plan, not proof of three independent custodians today.

#### A-15 (Info) — the non-custodial parts are genuinely aligned

The parts of goal 3 that concern **custody** are strong:

- client-side keys with bounded scrypt parameters (`crypto/wallet.py:87-146`);
- an on-chain DEX with no admin key;
- an HTLC bridge with no operator key on the SCCP leg;
- a full node that never signs for a user;
- a web origin with CSP, framing and referrer headers.

**Impact.** The custody half of goal 3 is already satisfied; the gap is the
word **"completely"** and the operational edges above, not the custody model.

**Recommendation.** Keep these properties and state them separately from the
decentralization claim; do not weaken them to make the wording simpler.

---

## 5. Goal 4 — a secure asset to hold long term

> "**A secure asset to hold long term.** Supply is capped and issued on a
> predictable schedule, keys are hybrid Ed25519 + ML-DSA-65 with no classical
> fallback, and every rule is verifiable from the chain. The aim is a coin that
> is safe to hold, not a token with an issuer." (`README.md:103-106`)

### 5.1 What is aligned

- **The cap is real and the premine is counted.** `block_subsidy` clamps to
  `max_money` (`chain/block.py:186-195`), and genesis sets `state.minted` to the
  native allocation total (`chain/genesis.py:723`), so the 4,200 ZQWX grant
  does not sit outside the 21,000,000 cap.
- **Keys are hybrid with no classical fallback.** A transaction needs both an
  Ed25519 and an ML-DSA-65 signature; addresses are version-1 programs over the
  full 32-byte hybrid key digest (`THREAT_MODEL.md:65-72`, `:112`).
- **Validation is deterministic and engine-free.** Signatures, registries, bonds,
  coinbase vesting and DEX arithmetic are consensus rules; no engine verdict is
  a block rule (`THREAT_MODEL.md:75-78`).
- **There is no admin key.** The DEX, bridge and token registry have no
  owner-only transaction path; token records are immutable
  (`chain/state.py:624-650`).
- **Recent audit findings are closed in-tree.** Gossip now rolls back a rejected
  object id (`node/service.py:1595-1640`), `/v1/gossip` spends the write guard
  (`node/api/node.py:66-85`), keyfile scrypt parameters are bounded
  (`crypto/wallet.py:87-146`), and the web origin sets CSP/framing/referrer
  headers (`deploy/explorer/nginx.conf:73,114-116`).

### 5.2 Misalignments

#### A-16 (High) — there is no finality gadget, and `BONDS.md` says there is

`BONDS.md:1-5` says the page is "normative for consensus behaviour, descriptive
of the code." Section 3 (`:50-84`) then describes epoch-boundary checkpoints,
`3 * weight >= 2 * total` finality, a `slash_equivocation` transaction and a
"finalised height" reported by the status route as if they exist.

They do not:

- `BlockHeader` (`protocol/models.py:489-507`) has no finality or attestation
  set; it carries the drand attestation only.
- `SLASH_EVIDENCE` (`chain/tx.py:424`) carries `proof_id`, `evidence` and
  `public_key` and is validated by `timeout.validate_slash`
  (`chain/tx.py:1604-1607`); it is the clock-witness slash, not finality
  equivocation.
- `IMPLEMENTATION_PLAN.md:138-147` says the finality design is "not wired into
  a block yet" and that the attestation field and signing loop are missing.
- `WHITEPAPER.md:1980-1989` and `THREAT_MODEL.md:114-115` both say there is no
  finality gadget and `reorg_depth` is unenforced.

**Impact.** A reader of `BONDS.md` can believe finality exists. A holder has
only cumulative-work confirmation; a deep reorg remains possible if an attacker
can produce more cumulative work. This is the largest gap in "secure to hold
long term", and it is a documentation correctness problem as well as a missing
feature.

**Recommendation.** Change `BONDS.md` §3 to "design, not implemented" (or move
it to a clearly labelled future-work section), add "no finality" to README §8
and to the goal, and implement checkpoints/attestations before claiming
long-term settlement security.

**P3 update (11/30/26).** Implemented: `BlockHeader.finality`, checkpoint
attestations with 2/3 bonded-weight finality, `State.finalized_height` in
`state_root`, reorg refusal below the finalised checkpoint, `/v1/finality` and
`/v1/status` reporting, and the distinct `slash_equivocation` transaction. The
finding is closed in code; it remains open for an external audit to check.

#### A-17 (High) — unaudited, no mainnet, and the security budget is uncalibrated

- `README.md:121` lists "Audited" under **"What this is not"** and adds "Do not
  put real money anywhere near it."
- `IMPLEMENTATION_PLAN.md:127` says the protocol and code "have not been
  independently audited"; `:128` says reward variance, pooling, draw incentives
  and bond sizing are unresolved; `:130` makes the launch decision explicit.
- `THREAT_MODEL.md:326-329`: "nothing has been deployed on mainnet."
- `ECONOMICS.md:31-36`: there is no tail emission and transaction fees are
  "negligible"; `:79-84` calls seal work negligible; `:125-130` shows a
  self-play pair can gross ~36% per day on its bond.
- `THREAT_MODEL.md:313-315` lists "Resistance to a well-funded attacker playing
  strong chess" as an explicit non-goal.

**Impact.** "Secure asset" is a research hypothesis, not a verified property.
The cost model is economic and unmeasured; the cryptographic audit is pending;
the network has never run with real value. The goal already says "The aim is",
which is the right hedge, but the rest of the sentence reads as a present-tense
guarantee.

**Recommendation.** Keep the aim, add "unaudited; no mainnet; test coins are
worthless" to the goal or the paragraph immediately after it, and publish the
external review and soak results before calling it safe to hold.

#### A-18 (Medium) — premine and early concentration

At audit time, `genesis/mainnet-premine.json` put 4,200 ZQWX in one key. At a
500 ZQWX bond, that was 8.4 bonds, or a roster of eight miners with almost
nothing left for fees; the grant holder could also fund miners and choose who
received the first capital. `ECONOMICS.md:152-161` proposes keeping the 500 bond
and requiring the 30-day testnet to show a self-play return below the cost of
capital before freezing it.

**Impact.** The supply cap is honest (the premine is counted), but the launch
distribution is concentrated: early issuance accrues to the grant holder and
the first roster. "Not a token with an issuer" is qualified by a fixed genesis
issuer allocation, even though there is no ongoing issuer.

**Recommendation.** Disclose the beneficiary and control; consider a vesting or
renunciation plan; or broaden the genesis distribution. At minimum, do not use
"no issuer" without the genesis-grant caveat.

**P1 update (11/30/26).** The allocation is broadened to three 2-bps tranches
(6 bps total) and the policy is in
[`../design/BOOTSTRAP.md`](../design/BOOTSTRAP.md). At 500 ZQWX per bond, the
grant now covers at most 25.2 bonds rather than 8.4, but it is still genesis
capital held by an operator set. The manifest entries are templates, not final
custody; they must be replaced by three custodians' public wallet data before
genesis freeze. The template-key handoff and the policy-only disbursement plan
remain findings until that replacement is published and the 30-day soak
calibrates the bond.

#### A-19 (Low) — the long-term security budget is not modelled

`ECONOMICS.md:31-36` says there is no tail emission and fees are negligible;
`:79-84` says the 16-bit seal is a rate limiter, not the security budget. After
the cap, the chain's security rests on chess work and bonds, not on fees.

**Impact.** If mining becomes unprofitable, the roster shrinks and the cost of
a fork falls. There is no fee market model and no minimum-roster analysis.

**Recommendation.** Model the post-cap security budget and a minimum viable
roster; keep the 30-day soak as the measurement that decides the parameters.

#### A-20 (Low) — no light client, so a holder verifies by running a node or trusting one

`IMPLEMENTATION_PLAN.md:155-156` says `state_root` and `roster_root` are
committed, but "there is no SPV or light-client verifier." A holder can verify
every rule only by running a full node and replaying the chain; otherwise the
wallet or explorer is showing that operator's view of the chain.

**Impact.** This is a usability and decentralization gap rather than a custody
one: the hosted explorer does not hold keys, but a holder who never validates
is trusting the explorer for balances and history. "Every rule is verifiable
from the chain" is true in principle, not for the default user path.

**Recommendation.** Document the distinction (holding needs no node; verifying
does); ship a light client or a signed checkpoint feed before presenting the
hosted explorer as a trustless view.

#### A-21 (Info) — the foundations are worth keeping

- Real cap with premine counted (`block.py:186-195`, `genesis.py:723`).
- Hybrid Ed25519 + ML-DSA-65 with no classical fallback
  (`THREAT_MODEL.md:65-72`, `:112`).
- Deterministic, engine-free consensus; no admin key; integer DEX arithmetic;
  HTLC atomicity.
- The 2026-11-29 audit's high/medium findings are fixed in this tree:
  gossip rollback, `/v1/gossip` guard, bounded KDF, CSP.

**Impact.** These are the foundations that make goal 4 plausible; they do not
close the finality, audit or economic-measurement gaps.

**Recommendation.** Preserve them; they are the reason the remaining work is
worth doing.

---

## 6. Cross-cutting documentation contradictions

The goals are not the only place where the README is stronger than the design
documents. These are worth fixing in the same pass, because a reader can hit
two contradictory statements a few screens apart.

| Claim | Where | Reality | Fix |
| --- | --- | --- | --- |
| "Closed-source and open-source engines compete on the same terms" | `README.md:90-91` | Mainnet row says "pinned Stockfish builds" (`README.md:288`); `WHITEPAPER.md:732-733` says pinned Stockfish is a *target policy*, not enforced; `THREAT_MODEL.md:321-323` makes proprietary engines a non-goal | Open arena is the decision: delete "pinned Stockfish builds" and keep the pin as optional hardening |
| "Engine miner ... only hurts itself by cheating" | `README.md:130` | Self-play is the central attack (`README.md:203-227`); a self-play pair earns (`ECONOMICS.md:118-161`) | Replace with the honest summary at `README.md:224-227` |
| "a successful collusion fraud proof slashes it" | `README.md:211` | The quality/challenge/panel layer was removed (`PROTOCOL.md:808-870`); there is no collusion or quality slash. `SLASH_EVIDENCE` covers clock witnesses (`chain/tx.py:424`, `:1604-1607`) and `apply_stall_slash` covers a proven stall | Delete or point to the two slashes that exist |
| "Refusing to co-sign forfeits the match bond" | `README.md:216` | There is no match bond (`BONDS.md:14-22`); the registration bond is not slashed for liveness failures (`BONDS.md:24-29`) | Correct the sentence |
| "Every settled match is a real ... game" | `README.md:95-96` | Draws never become `WinProof`s (`PROTOCOL.md:185`, `WHITEPAPER.md:624`); only decisive games are archived | Say "every decisive match"; do not add draw attestations |
| "No operator holds the coins, the keys or the game record" | `README.md:99-100` | At audit time a single key held the 4,200 ZQWX grant (`genesis/mainnet-premine.json`); P1 split it into three template tranches and scheduled the custodian handoff; the relay holds draw transcripts and its roster was operator-edited | Qualify the claim and publish the three-custodian handoff |
| "nodes_per_move is pinned ... expected work is identical" | `README.md:259` | `--nodes-per-move` and `--depth` override it (`cli/miner.py:214-221`); hardware is unobserved | Say "same rules, not same hardware" |
| "Completely decentralized" | `README.md:99` | The shipped relay is a roster whitelist (`RUN_A_TESTNET_MINER.md:401-403`); the seed list is one publisher/one peer (`data/seeds.json`); the explorer is one origin | Say "decentralized validation, non-custodial settlement" |
| Finality checkpoints and `slash_equivocation` exist | `BONDS.md:1-5`, `:50-84` | No header field, no finality tx, not wired (`IMPLEMENTATION_PLAN.md:138-147`); `WHITEPAPER.md:1980-1989` says there is none | Mark §3 as design, not implemented |
| "not a chess rating system" | `README.md:119` | The node serves Glicko-2 ratings at `/v1/ratings` (`ratings.py`, `PROTOCOL.md:1861`) | Say "not a general chess rating system; miner ratings only" |
| "the relay's own witness covers the normal path" | `README.md:132` | Mainnet requires 3 witnesses (`config.py:752`); the stack runs three keys (`deploy/init_testnet_stack.py:53-64`) | Explain that the quorum is a key count, not independent operators |

---

## 7. Suggested goal wording

The fastest fix is to make the README say what the design documents already say.
A version that keeps the ambition but stops overstating the present:

- **Engine arena.** "An ongoing arena for chess engines. Any UCI engine is
  eligible; Stockfish is the default reference engine, not an admission
  requirement. Engine fingerprints and search limits are self-declared rather
  than verified, and the shipped relay currently admits a curated roster.
  Winners that produce a block are paid; draws pay nothing."
- **Game archive.** "A permanent, public archive of decisive, legally verified
  games. Draws are not proofs, are not committed to the chain, and do not affect
  ratings; quality is not a consensus property, and the archive is only as
  permanent as the chain's finality."
- **Decentralization and custody.** "Non-custodial settlement with decentralized
  validation. User keys, the DEX and the HTLC bridge have no custodian. The
  current deployment still relies on operator-run relays, seed lists, an
  explorer and clock witnesses; these are trust edges, not custody."
- **Asset.** "A candidate long-term asset. Supply is capped and issuance is
  predictable; keys are hybrid post-quantum. It is unaudited, has no finality
  gadget, and has never run on mainnet. Test coins are worthless."

This is not a rhetorical downgrade. Each sentence names a property the code
already documents; the current goals name properties the code does not yet
guarantee.

---

## 8. What is genuinely aligned

It is worth being explicit about the parts that are not broken:

1. **Non-custodial user funds.** Client-side keys, an on-chain DEX and an HTLC
   bridge are the hard part of goal 3, and they are implemented.
2. **Archival block storage.** The chain keeps block bodies and PGNs; only
   snapshot caches are pruned.
3. **A real supply cap.** The 21,000,000 ZQWX cap includes the premine; the
   halving schedule sums to the cap.
4. **Post-quantum transaction signatures.** Hybrid Ed25519 + ML-DSA-65 with no
   classical fallback is stronger than most deployed chains.
5. **Deterministic, engine-free validation.** No engine verdict can change a
   block; proofs are replayable by anyone.
6. **No admin key.** The DEX, bridge and token registry have no owner-only
   transaction path.
7. **Recent security work.** The high/medium findings in
   `DEEPSEEK_AUDIT_11_29_26.md` are closed in this tree: gossip id rollback,
   `/v1/gossip` guard, bounded scrypt, and CSP/framing headers.

The gaps are real, but they are concentrated in policy, the deliberate exclusion
of draws from consensus, one missing consensus feature (finality), and the
audit/mainnet process. They are not evidence that the core design is unsound.

---

## 9. Recommended order of work

| Priority | Work | Why |
| --- | --- | --- |
| 1 | Fix the README and `BONDS.md` claims listed in §6 | A reader should not learn the real limits by finding two contradictory documents. This is a one-commit fix and removes most of the misalignment. |
| 2 | Record the open-arena policy and open relay admission | Goal 1 cannot be stated honestly until "any UCI engine" and "pinned Stockfish builds" are reconciled, and the public relay's roster is permissionless. |
| 3 | Confirm wins-only and reword Goal 2 | Draws cannot become proofs; the code already builds only `WinProof` from decisive games. Say "decisive games" and remove "every settled match" language. |
| 4 | Implement finality/checkpoints | This is the one missing consensus feature. Until then, "permanent" and "secure to hold" are economic claims, and `BONDS.md` §3 is wrong. |
| 5 | Require witness independence or document the quorum | A 3-key quorum held by one operator is not a decentralized clock; a forged flag can cost an honest miner 10% of its bond. |
| 6 | External audit, 30-day soak, parameter freeze, launch decision | These are already the gates in `IMPLEMENTATION_PLAN.md` 2.4; do not call the asset secure before they close. |

---

## 10. Method, limits and reproduction

**Method.** This review read the four goals, then followed each claim to the
code or the design document that implements or qualifies it. The key paths
were engine admission (`cli/miner.py`, `chess/engines.py`,
`miner/matchmaker.py`), draw handling (`protocol/models.py`,
`protocol/verification.py`, `miner/engine_miner.py`), ratings (`ratings.py`),
finality (`protocol/models.py`, `chain/tx.py`, `chain/block.py`), premine
accounting (`chain/genesis.py`, `chain/block.py`), storage
(`chain/storage.py`, `chain/state.py`), seed discovery (`node/discovery.py`,
`data/seeds.json`) and the deployment (`deploy/init_testnet_stack.py`,
`deploy/explorer/nginx.conf`).

**Limits.**

- This is a static review. No code was changed.
- I did not run the full suite, a real-engine game, or an external audit. The
  baseline below is a spot check, not a substitute for `make check`.
- I did not audit the cryptography or `contracts/EthHtlc.sol`; the existing
  audit covers those areas.
- Mainnet has never run, so several claims are design-only. Where a claim is
  about the current deployment, I said "current" or "shipped stack"; where it is
  about the intended design, I said "design."
- Line numbers are from commit `1f072e3` and will drift.

**Baseline.**

```bash
cd /Users/nate/Code/somecryptochessproject
.venv/bin/python -m pytest tests/unit/test_version.py tests/unit/test_ratings.py -q
# 22 passed

.venv/bin/python -m sccp.cli --version
# sccp 0.51.1 (protocol v1)
```

**Sign-off.** The project is a serious prototype with unusually honest design
documents. The four goals are the strongest claims in the repository: they are
written as present-tense guarantees, while the whitepaper, threat model and
economics page describe a research system with known limits. Align the goals
with those documents first. The decisions recorded in §11 are an open arena and
wins-only settlement; finality remains the consensus feature to build or to
narrow the goals around.

---

## 11. Action plan to close the gaps

This is the implementation counterpart to §9. It records the decisions taken
after the sign-off; the evidence above is unchanged, and the decisions below
resolve the open recommendations. The sequence is deliberate: make the public
claims true first, record the engine and draw policies second, then build the
one missing consensus feature — finality. Decentralization and audit work run
in parallel.

**Recorded decisions (11/30/26).**

1. **P1 is an open arena.** Any UCI engine can play. Stockfish is the default
   reference engine, not an admission requirement; `--require-pinned-engine` is
   optional hardening for an operator who deliberately runs a curated venue, not
   the public default.
2. **P2 is wins-only.** Draws cannot become proofs. Only decisive games are
   settled, archived as consensus artifacts, or counted by the rating. A draw
   may exist as a relay/UI transcript, but it is not a proof.

**Guiding rule.** Every goal property is either shipped and tested, explicitly
partial, or design-only. No goal may use an absolute word ("completely",
"every", "permanent", "secure") without that status beside it.

### 11.0 Sequence at a glance

| Priority | Work | Goals | Rough effort | Exit criterion |
| --- | --- | --- | --- | --- |
| P0 | Truth repair: goals, README, `BONDS.md` §3, status board | 1-4 | days | No contradictory public claims |
| P1 | Open-arena policy and permissionless relay admission | 1 | 1-2 weeks | Any UCI engine eligible; new miner joins without operator action |
| P2 | Wins-only settlement | 1, 2 | 1 week | Only wins are proofs, archived, and rated; draws are explicitly non-proof |
| P3 | Finality/checkpoints | 2, 4 | 4-8 weeks | A finalized block cannot be reorged |
| P4 | Decentralization hardening | 3 | parallel, 4-8 weeks | Measured independent relays, seeds, witnesses, mirrors |
| P5 | Audit, soak, freeze, launch decision | 4 | 6-12 weeks, gated | Audit closed, soak measured, params frozen |

### 11.1 P0 — Truth repair (this week, docs only)

**Status (11/30/26): complete.** The four goals were rewritten in `README.md`
with the testnet banner and a capability matrix; `BONDS.md` §3 and the README
security model now say finality is design-only; and the README engine, witness,
self-play, draw, rating and hardware claims were corrected. Findings above quote
the pre-P0 text at commit `1f072e3` and remain as the record of what changed.

This is the highest-return work. It does not make the protocol stronger, but it
removes most of the misalignment immediately.

| Action | Done when |
| --- | --- |
| Rewrite the four goals using §7 and the decisions above | The README goals no longer claim "completely decentralized", "every settled match", "well-played", or "secure asset" without qualification; Goal 2 says decisive games and draws are not proofs |
| Mark `BONDS.md` §3 as **design, not implemented** | No present-tense claim that checkpoints, `slash_equivocation` or a finalized height exist; the README says "no finality gadget" |
| Fix the contradictions in §6 | One engine policy; no "only hurts itself", "collusion fraud proof", "match bond", "identical expected work", "no operator holds the coins", or "not a chess rating system" overclaims |
| Add a status banner | "Testnet only. Unaudited. No mainnet. Test coins are worthless." appears near the goals |
| Add a capability matrix | Each goal property is labelled **shipped / partial / design-only / not planned**, with a code or test link |

**Acceptance.** A reader cannot find two contradictory statements about the
same property. `pytest tests/unit/test_docs_addresses.py` stays green.

### 11.2 P1 — Open arena and open relay admission (1-2 weeks)

**Status (11/30/26): complete.** The policy table allows any UCI engine with
Stockfish as the default reference engine; the relay has a `roster_source =
"chain"` mode that builds `RosterEntry` objects from `/v1/epochs/{e}` and follows
later epochs; the no-`relay.json` admission test is
`tests/unit/test_epoch_follower.py::test_a_chain_roster_admits_a_miner_without_a_relay_json_file`;
and [`../design/BOOTSTRAP.md`](../design/BOOTSTRAP.md) publishes the 6-bps
three-tranche genesis custody/disbursement/faucet plan. The manifest currently
holds template keys; replacing them with three custodians' public wallet data is
a pre-launch gate, not an open P1 code item. The remaining operational gap is
that a new miner still needs bond capital and two epochs of availability before
its first match.

**Decision: open arena.** Any UCI engine can play. Stockfish is the default
reference engine, not an admission requirement, and the engine fingerprint is a
self-declared label, not a proof of identity.

1. **Remove the pinned-policy contradiction.** Delete "pinned Stockfish builds"
   from the policy table (`README.md:288`) and any text that says a non-pinned
   engine is excluded. State: "any UCI engine; Stockfish is the default
   reference engine. `--require-pinned-engine` is optional hardening for a
   deliberately curated venue, not the public default."
2. **Make relay admission permissionless.** The clean implementation is already
   close: `GET /v1/epochs/{e}` returns `roster`, `availability` and `quotas`
   (`node/models.py:227`, `node/service.py:986`). Add a
   `roster_source = "chain"` mode to the relay that polls that route and builds
   `RosterEntry` objects from chain registrations and availability commitments.
   Keep `relay.json` as a static/curated fallback, but do not use it for the
   public relay.
3. **Replace "same terms."** Say "same rules, not same hardware." The protocol
   cannot observe engine identity, search limit or hardware. The fingerprint is
   a label, not a proof.
4. **Publish the bootstrap plan.** Done: the grant is 6 bps in three 2-bps
   tranches and [`../design/BOOTSTRAP.md`](../design/BOOTSTRAP.md) discloses the
   template-key handoff, the minimum bootstrap-roster program, the no-pre-sale
   rule and the renunciation paths. For testnet, the existing faucet is the bond
   source; a persistent public quota remains future work. Calibrate the bond and
   subsidy only after the 30-day soak. The final three custodian keys, manifest,
   genesis hash and pin are a pre-launch gate.

**Acceptance.** The policy table says "any UCI engine"; no document says pinned
Stockfish is required; a new miner joins without operator action; the goal no
longer promises hardware or engine equality.

### 11.3 P2 — Wins-only settlement (1 week)

**Decision: only wins are proofs.** A draw cannot become a `WinProof`, a block
body entry, an archive record, or a rating result. The code already enforces
most of this: `build_win_proof` calls `validate_pgn(..., require_win=True)`
(`protocol/transcript.py:644-657`), and the rating walks `WinProof` objects on
the adopted chain (`ratings.py:161-177`). The work is to make the policy
explicit, tested, and consistent.

**Status (11/30/26): complete.** `SettledGame` now rejects a non-decisive result
and has no draw score branch; `RatingPoint.draws`/`MinerRating.draws` remain in
the API shape but are documented as always zero; `/v1/games` carries
`wins_only: true`; the games list, PGN exporter and rating views say "decisive";
and `tests/unit/test_chain_mempool.py` proves a fully signed drawn PGN is refused
by mempool admission.

**Protocol and docs:**

- Keep `WinProof` as the only settlement artifact. Do not add a `DrawProof` or
  accept `1/2-1/2` inside `WinProof`.
- Keep the existing `require_win` tests and add an end-to-end test that a signed
  drawn PGN cannot enter the mempool or a block
  (`tests/unit/test_pgn_valid.py:93-106`).
- Reword Goal 2 to "a permanent, public archive of decisive, legally verified
  games." Say draws are not proofs, are not committed to the chain, and do not
  affect ratings.
- Remove any "every settled match" wording that implies draws are settled. A
  relay/UI draw transcript, if kept, must be labelled non-consensus and must
  never be presented as a proof.

**Ratings and UI:**

- Keep ratings decisive-only. Either remove the unreachable draw branch in
  `SettledGame.scores` and its unit test (`ratings.py:153-158`,
  `tests/unit/test_ratings.py:159-172`), or mark it explicitly dead; do not count
  draws.
- Make `/v1/games`, the PGN export and the explorer say "wins only" and avoid
  implying a complete draw record.

**Acceptance.** No draw can become a proof, block body entry, archive record, or
rating result. Goal 2 says "decisive games." A drawn game is visibly outside
consensus.

### 11.4 P3 — Finality/checkpoints (4-8 weeks)

**Status (11/30/26): complete in-tree.** The build order below was followed:
signatures and `/v1/finality` existed before `BlockHeader.finality`; the engine
miner signs a checkpoint once per node-provided height/hash; the node's builder
includes the collected set; `connect_block` receives the resolved checkpoint;
`State.finalized_height`/`finalized_hash` are in `state_root`; `Chain` refuses a
conflicting heavier branch below finality; `/v1/status` reports the height and
lag; `slash_equivocation` burns a contradictory signer. Regression coverage is
`tests/unit/test_chain_finality.py` (partial-set non-finality, 2/3 finality,
non-roster rejection, restarted state round-trip, heavier conflicting fork
refusal, node collection, equivocation slash). This is code-complete, not an
audit or a mainnet claim: no external review has checked it and no mainnet has
run it.

Implement the design in `BONDS.md` §3, but in the order
`IMPLEMENTATION_PLAN.md:138-149` requires:

1. Attestations ride in a block **after** the checkpoint header.
2. `connect_block` receives the checkpoint header from the chain.
3. The engine miner gets a signing loop.
4. The node gets a route to collect attestations.
5. Only then add the header field.

Do not ship the header field first. That would repeat the
`max_games_per_block` mistake: a consensus field nothing supplies.

Also:

- Add a distinct finality-equivocation slash. `SLASH_EVIDENCE` is currently
  clock-witness evidence only; `chain/timeout.py:411-417` explicitly rejects
  proof equivocation.
- Report the finalized height in `/v1/status`; show it in the wallet and
  explorer.
- Refuse to reorg a finalized block.
- Test 2/3 finality, 1/3 non-finality, conflicting checkpoints, deep-reorg
  refusal, restart recovery and non-roster signer rejection.

If finality is not built, remove the finality language and qualify "permanent"
as "retained by archival nodes until a reorg or reset." That is the honest
fallback.

**Acceptance.** A block with 2/3 bonded-weight attestations is final; a 1/3
checkpoint is not; a conflicting finality proof slashes the signer; a deep reorg
that would cross a finalized block is refused.

### 11.5 P4 — Decentralization hardening (parallel, 4-8 weeks)

This is where Goal 3 lives. Do not use "completely"; define measurable targets.

- **Relays:** ship at least two independent public relays and a self-host guide;
  make the roster chain-backed.
- **Seeds:** at least three independent seed publishers, signed seed documents,
  and a default list with more than one publisher and peer. Today
  `data/seeds.json` is one publisher and one peer.
- **Explorer:** publish a self-hosted or mirrored build; make sure the wallet
  works against any node, not only `app.proofofchess.com`.
- **Clock witnesses:** require three independent operators on distinct ASNs for
  the shipped stack. The existing provenance index already derives
  funder/subnet/ASN for roster members; extend that idea to witness coverage and
  have the relay refuse to pair below independent coverage. Document that
  consensus still counts keys, not legal entities.
- **External dependencies:** support redundant drand sources and Ethereum RPC
  endpoints; keep the HTLC timelock/preimage as the custody guarantee.
- **Light client:** ship one, or a signed checkpoint feed, before presenting the
  hosted explorer as a trustless view.

**Acceptance metrics.** A new miner joins without operator action; a node
bootstraps from three independent seed publishers; three witnesses run on three
ASNs; the wallet works against a self-hosted node and explorer; no single hosted
origin is required.

### 11.6 P5 — Asset safety, audit and economics (6-12 weeks, gating)

Do this after P2/P3 so the soak measures the real protocol.

- **External audit:** consensus, hybrid cryptography, wallet/key handling,
  proof/clock lifecycle, the bridge contract, and the web/deploy path.
- **30-day soak:** measure self-play return, reward variance, time-to-first-win,
  draw rate (informational only), archive/snapshot growth, finality/reorg
  behavior, witness coverage and relay admission latency.
- **Freeze parameters and genesis:** publish the reviewed parameter set, genesis
  document and genesis hash from a clean checkout.
- **Premine:** publish beneficiary/control and vesting or renunciation; consider
  broadening the genesis distribution.
- **Economics:** model the post-cap security budget, minimum viable roster, fee
  market and the effect of unpaid draws.
- **Capacity:** benchmark disk and snapshot growth at corpus scale; publish a
  retention/archival policy.
- **Launch decision:** an explicit go/no-go covering audit, soak, legal/licensing
  and the option to remain testnet-only.

**Acceptance.** Audit findings closed or documented; soak report published with
numbers; parameters and genesis frozen; premine control disclosed; a go/no-go
record signed.

### 11.7 First three moves

1. **This week:** P0. Rewrite the goals, mark `BONDS.md` §3 design-only, fix the
   README contradictions.
2. **Next two weeks:** P1. Record the open-arena policy and make the relay
   roster chain-backed.
3. **Then:** P2. Confirm wins-only, reject draw proofs, and reword Goal 2 to
   "decisive games."

P3 finality follows, then P4 and P5. P4's quick wins (a second seed publisher, an
explorer mirror, independent witness hosts) can start immediately.

### 11.8 What not to do

- Do not add a finality header field before the signer and collection loop exist.
- Do not add a draw proof or count a draw in ratings; only wins are settlement
  artifacts.
- Do not require pinned Stockfish on the public relay; it is a default, not an
  admission rule.
- Do not claim "completely decentralized" or "well-played" as consensus
  properties.
- Do not change bond or subsidy values before the 30-day soak; the current
  economics explicitly say they are uncalibrated.
- Do not call the asset "secure" until the external audit and mainnet-readiness
  gates close.

### 11.9 Definition of done for this plan

- Each of the four goals has a status label: shipped, partial, design-only or not
  planned.
- Every absolute claim links to a test or a code path that enforces it.
- The README, whitepaper, threat model, economics page, `BONDS.md` and relay
  guide agree on open-arena policy, wins-only settlement, finality and
  decentralization.
- `make check` is green, and this audit's High findings are either closed or
  explicitly accepted with a dated decision.
