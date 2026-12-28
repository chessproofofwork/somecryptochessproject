# Mainnet blockers — the runbook before publication

| | |
| --- | --- |
| **Date** | 2026-12-09 |
| **Snapshot** | `main` after `sccp 0.76.0` (the `rules_hash` bundle and the `PQ-01` decision) |
| **Question** | What has to be true before `MAINNET.genesis_hash` is published? |
| **Shape** | Thirteen gates: the eight the corpus already carries (§2) and the five this page adds (§3–§7). Each names a *done when* a stranger can check without reading this repository's intentions |
| **Authority** | `PROTOCOL.md` is normative for anything on the wire. This page changes no rule; it is the executable half of `IMPLEMENTATION_PLAN.md` §2.4 and the P3 rows of `META_ANALYSIS_12_9_26.md` §7 |
| **Status** | Nothing on this page is done. §9 is the append-only log where that stops being true |
| **Amended** | 2026-12-16 — withdrew the `A-18` custodian-handoff gate; the premine and its template keys were removed on 2026-11-30 |

## 0. How to read this

- One section per gate. A section that names a file, a command or a test is telling you where the
  evidence lives, not where the work is comfortable.
- A gate closes with an **artefact** — a green test, a recorded number, a signed decision — not with
  a paragraph. A run recorded only in prose is not a gate.
- Three gates cannot be closed inside this tree: the external audit of `contracts/EthHtlc.sol`, the
  external review of the protocol, and the 30-day soak (§2). They are listed with the rest anyway,
  because a checklist that omits the calendar items is how a launch gets declared on the code alone.
- §5 and §6 are **policy**, and both say where the line is: none of it is consensus. A node that
  refuses an HTTP request is not forking; a node that refuses a block is. No field in this page may
  ever reach `NetworkParams` or `rules_hash`.
- The order matters (§1). The three decision gates — parameters frozen, dependency checked,
  screening in place — all have to land **before** the genesis hash is pinned, because after it they
  are migrations.

## 1. What "publishing mainnet" means here

Four acts are irreversible. §2's standing gates and §3–§7's five new ones exist to make each of them
defensible, and they land in the order below because of it:

1. The genesis document is committed and `NetworkParams.genesis_hash` is pinned. Mainnet is
   `3624d3b8853d4ec9685236f47b938d5d49c9fa38a4cc8b2ae6cf175fdf0101e9` today (`config.py:1032`);
   any change to a field `rules_hash` commits changes it, which is why 0.76.0's consensus bundle
   regenerated all three networks at once.
2. `data/seeds.json` is published with the first real seed, and the bundled document points at it.
3. `EthHtlc` is deployed and `SCCP_ETH_HTLC_CONTRACT` is published through `GET /v1/bridge`
   (`configured: true`). Until then the bridge is visible and inert, which is what a fresh testnet
   stack reports today.
4. The go/no-go record (§8) exists, dated and signed, including the option of **not** launching.

The onboarding reserve is not an act and has no custodian: `onboarding_reserve_address()` is a
protocol-owned account with no private key, funded by 10% of fees and spent only by
`_onboarding_sponsored` (`ONBOARDING.md` §5). The 5,050 ZQWX bootstrap window is paid to miners by
consensus, not held by anyone. `BOOTSTRAP.md` is pre-11/30 history and has no current handoff
instruction.

Before (1), every one of these is a rehearsal and a reset costs nothing. After (1), a change is a
migration with a plan as expensive as `PQ_MIGRATION.md`. That asymmetry is the only reason this page
insists on an order.

## 2. The standing gates

These already exist in the corpus. The table is here so the five gates added below sit in the same
list rather than beside it.

| Gate | Recorded in | State | What it blocks |
| --- | --- | --- | --- |
| Freeze the mainnet parameters (`wins_required`, maturity, claim window are marked provisional) | `IMPLEMENTATION_PLAN.md` §2.4 | **Open** | act (1) |
| External review of the protocol, consensus, cryptography and the clock lifecycle | `IMPLEMENTATION_PLAN.md` §2.4; `A-17` | **Open, not in-tree** | act (1) |
| External audit of `contracts/EthHtlc.sol` plus a published static-analysis run | `THREAT_MODEL.md` §6 item 6; `IMPLEMENTATION_PLAN.md` §2.3 | **Open, not in-tree** | act (3) only — the chain can launch with the bridge disabled |
| 30-day soak with the measurement harness (RSS, DB growth, a `k_max` block) | `META_ANALYSIS_12_9_26.md` §7 P2/P3; `CAPACITY.md` §4 | **Open, gated on a stable deployment** | the parameter freeze |
| Operations runbooks rehearsed and timed | §2.4; `docs/operations/` (the pages exist) | **Partial** — written, never timed | act (1) |
| A published economics model: miner behaviour, attack costs, why these parameters | §2.4; `A-19` | **Open** | the parameter freeze |
| Legal review: entity, terms, jurisdiction, sanctions, geo-restriction | §2.4 ("an explicit go/no-go record covers … legal/licensing review") | **Open — this page is its first written form** (§5, §6) | acts (3) and (4) |
| The go/no-go record itself | §2.4 | **Open by definition** | act (4) |

`A-18` is not a gate: the premine and template keys were removed on 2026-11-30, and the onboarding
reserve is a protocol-owned address with no private key (`ONBOARDING.md` §5). `BOOTSTRAP.md` §2 is
pre-11/30 history.

## 3. Gate 1 — test the bridge

### 3.1 What is tested today

| Suite | Tests | What it actually pins |
| --- | ---: | --- |
| `tests/unit/test_bridge.py` | 16 | The SCCP half. Lock→claim pays the preimage holder from escrow; a wrong preimage is refused; a claim is impossible once `timelock_height` is reached; a refund only after it, and only by the locker; a variant token escrows too; a stale timelock and an unfunded amount are refused, so is a lock past the escrow horizon; a lock naming its own sender as beneficiary is refused (`I-07`); the record is committed under the state root and survives a snapshot; a closed lock leaves the ledger once buried. Plus the environment: one SCCP network maps to exactly one Ethereum chain, the operator overrides are the only way to change it, a malformed contract address and zero confirmations/margin are refused, and `/v1/htlcs` reports the locked record |
| `tests/unit/test_bridge_eth.py` | 31 | The Ethereum client. Calldata for `lock`/`claim`/`refund`/`getLock`, the seven-word `Lock` decode, the confirmation depth, receipt parsing, `eth_chainId` and `eth_blockNumber`, the EIP-1559 send path and an explicit gas price |
| `tests/unit/test_bridge_orders.py` | 23 | The order book. Body validation, the `order_id`/`take_id`/`cancel_id` domain hashes, the SCCP timelock derived from the ETH one plus `sccp_margin`, both signatures, the withdrawal outcomes |
| `tests/unit/test_bridge_evm.py` | 15 | secp256k1: the affine group law and the signer, against known vectors |
| `contracts/test/EthHtlc.t.sol` | 8 | The contract. Lock→claim pays the beneficiary; a refund is only after the timelock and only by the depositor; a wrong preimage is rejected; a claim after the timelock is rejected; a closed lock cannot be closed twice; an empty value and a past timelock are rejected; `receive()` reverts `NoEther`; a timelock past the cap is rejected. Runs in CI (the `contracts:` job in `.github/workflows/ci.yml`, `make contracts-test`) |

### 3.2 What that does not test

This is the part the gate exists for. Each row is work, not a caveat.

| Gap | Why it is not covered today | Why it matters |
| --- | --- | --- |
| **The Python↔Solidity seam** | Every Python test stubs the JSON-RPC (`test_bridge_eth.py` monkeypatches `_rpc` and uses the literal URL `"http://anvil"`), and every Solidity test runs against Foundry mocks. Nothing in CI starts Anvil beside a node | The order of the seven words in `Lock` is pinned twice — once in Solidity, once in the Python fixture — so a struct change on one side can pass both suites. Only `docs/guides/TEST_DEVNET_BRIDGE_DEX.md` exercises the seam, by hand |
| **The adversarial cross-chain matrix** | No test walks the cases in §3.3 | The bridge's risk lives *between* the two legs, which is the part no unit test owns |
| **Failure injection** | Nothing simulates an RPC dying after the ETH leg is locked | The user's ETH is escrowed and the SCCP leg does not exist. Recovery is the ETH `refund` after the timelock, and nothing proves the CLI says so |
| **The contract audit** | Unchanged from `THREAT_MODEL.md` §6 item 6: unaudited, no Slither-class run published. `S-04` read it and found nothing; that is a reading, not an audit | act (3) |
| **Load** | Nothing measures the RPC rate a node or relay sustains, or the growth of escrowed HTLC records | `L-04`'s prunable record is the storage half of the same question |

### 3.3 The adversarial matrix

Fill this with tests, not with prose. "Refused" means a stable reason in `PROTOCOL.md` §10's
vocabulary, so the CLI can print it.

| # | Scenario | Must end in |
| --- | --- | --- |
| T3.1 | The preimage becomes public the moment the taker claims ZQWX, so a third party races the ETH `claim` | harmless by construction and pinned by a test: `claim` pays the stored `beneficiary`, so a front-runner's transaction moves the funds to the same address. What must not happen is a claim that pays the caller |
| T3.2 | Timelocks overlap at the margin edge (`sccp_margin` − `reorg_depth`) | exactly one ordering is safe, and the builder that would produce the other refuses before signing |
| T3.3 | An ETH reorg deeper than `confirmations: 6` after the maker acted on the receipt | the SCCP claim stands; the ETH leg is re-read at claim time and the stale receipt is refused |
| T3.4 | A lying RPC: `getLock` returns a lock that does not exist; `eth_getTransactionReceipt` reports success for a reverted transaction | `verify_lock_receipt` and `_confirmed_receipt` (`bridge/eth.py`) refuse both |
| T3.5 | Two takes published against one order | the second is refused with a reason, not won by a race |
| T3.6 | A take after the cancel, a cancel after the take | one lands, the loser is refused, and no order is left with a dangling timelock |
| T3.7 | RPC unreachable after the ETH lock | the CLI names the refund path and its height, and does not advise retrying `take` |
| T3.8 | A gas spike leaves the lock transaction pending past the SCCP timelock | the CLI refuses to proceed and states the refund path |
| T3.9 | A take whose `sccp_timelock_height` is already in the past when it is mined | refused at validation, and the ETH leg is never locked |

### 3.4 The run

1. **T1 — devnet, by hand.** `docs/guides/TEST_DEVNET_BRIDGE_DEX.md` end to end: Anvil, deploy
   `EthHtlc`, publish an order, take it, both claims, then both refund paths (§6.6 of that guide).
   Record heights, tx hashes and wall-clock time.
2. **T2 — Sepolia, by hand.** `docs/guides/TEST_TESTNET_BRIDGE.md`, with the real confirmation depth
   (6) and the real `sccp_margin` (24 blocks). This is the only rehearsal of the confirmation wait.
3. **T3 — the matrix above, as tests.** Stub the RPC for the deterministic rows; keep T3.3 and T3.7
   as Anvil-backed integration tests behind the slow target the freeze runs.
4. **T4 — failure injection** beyond T3.7: kill Anvil mid-`take`, restart it, and confirm a second
   run is idempotent rather than duplicating a lock.
5. **T5 — the audit.** `forge test`, a published Slither-class scan, then the external review.
   Findings closed or documented in the style of `docs/audits/`.

### 3.5 Done when

- Both guides have been run on the exact commit that is to be frozen, and §9 carries their heights
  and tx hashes.
- Every row of §3.3 exists as a test, and the suite fails if the guard is removed.
- The `EthHtlc` audit and the static-analysis run are published and closed.
- Gate 4 (§6) is in place. A bridge that passes T1–T4 and cannot refuse a sanctioned counterparty is
  not shippable, so these two gates close together — or the bridge ships disabled
  (`configured: false`, which is what `GET /v1/bridge` already reports).

## 4. Gate 2 — test custom crypto creation

A new crypto on this chain is a **chain-registered variant token**: one signed `register_token`
transaction names a ruleset the node already verifies, fixes the supply schedule and derives the
asset id (`PROTOCOL.md` 15; `docs/guides/CREATE_YOUR_OWN_CRYPTO.md`). It is permissionless and
immutable — no owner key, no mint function, no metadata edit after the block lands.

### 4.1 What is tested today

| Suite | What it pins |
| --- | --- |
| `tests/unit/test_registered_token.py` (9) | A registration is ordinary consensus state: a certificate, a PGN and a win proof for a token that did not exist at the parent tip verify exactly like a standard one's. Wrong openings and wrong PGNs are refused (`ProofVerificationError`, `RelayError`). A custom token's proof is never weighed, so the body that carries only it is a heartbeat: it fills no quota slot, mints no subsidy, earns no chain work and carries no finality weight, and a block of token proofs alone is refused as a proof-count failure (`tests/unit/test_chain_finality.py::test_a_token_win_carries_no_finality_weight`). A token proof does ride as an extra beside a full quota of weighed proofs, and the token's mint then splits between the sealer and the winner who won it (0.80.7) |
| `tests/unit/test_chain_tx.py` (§ `register_token`, ~10 cases) | The initial supply is credited; `display_name` and `symbol` are metadata, not identity; the 64-bit ticket namespace works; a token without its own opening lines falls back to the network book; two tokens may share a name *and* ticker and still differ by id; the fee must be in the sender's balance |
| `tests/unit/test_chain_chain.py:368` | The record survives a snapshot and a rebuild — it is state, not a view |
| `tests/unit/test_api.py:384` | The wallet builds it and the account overview lists the registration among the transactions |
| `tests/unit/test_wallet_dex.py` | A pool for a fresh token gets the canonical pair, and the locked floor is `NetworkParams.minimum_liquidity`, not the old module constant |

### 4.2 What that does not test

| Gap | Why it matters |
| --- | --- |
| **The CLI command** | `grep -rn 'register-token' tests/` is empty. `src/sccp/cli/dex.py:208` is the path a user actually takes, and it is the one with the fee prompt, the ticket pre-check (`dex tokens`) and the "is it free" round trip |
| **The immutability matrix** | Nothing attempts a second registration on a taken ticket, a re-registration with different `decimals`/`ruleset`/subsidy, or `update_registration` pointed at a token id. If any of those is refused for the wrong reason, the guide's "immutable" promise is a claim rather than a rule |
| **Settlement across the registration block** | `test_registered_token.py` covers same-block settlement. The cross-block case — a transfer of a token whose registration is one block old — is unpinned |
| **Supply over time** | Nothing asserts that a registered token mints *only* through settled proofs and *never* at height 0. "No premine" is the chain's central claim, and for a registered token it is currently a reading of the code |
| **The web path** | `useTokenRegistry.ts`, `TokenTable.tsx` and `TokenLookup.tsx` render registered tokens, and no test asserts a freshly registered token appears after one block in the picker and on the DEX page |
| **Impersonation** | React escapes by default (no `dangerouslySetInnerHTML` in `src/web/src`), so the residual is not script injection — it is a lookalike: a token named `ZQWX` or a homoglyph ticker. The chain cannot refuse it, because registration is permissionless. Nothing warns |
| **A mainnet-parameter dry run** | The guide uses testnet and devnet parameters. Nobody has registered, paired and swapped a token on a devnet built from the `MAINNET` values (`minimum_liquidity`, `fee_ceiling`, the real fee) |
| **A bad registration's blast radius** | A subsidy schedule the chain cannot fund, or a ruleset the node does not ship, must be refused at validation time — not accepted and then unplayable. Worth one case per refusal reason in the stable vocabulary |

### 4.3 The run

1. **R1 — devnet on mainnet parameters.** `deploy/bootstrap_devnet_stack.py` with the `MAINNET` field
   values, then the guide's §3–§7: register, wait a block, see it in the wallet picker, create a pool
   at the real floor, add and remove liquidity, swap both directions.
2. **R2 — testnet, with a real fee.** The same run on `testnet` with a funded keyfile, so the fee and
   the maturity experience are the ones a user gets.
3. **R3 — the lookalike table.** Register a `ZQWX`-named token and a homoglyph ticker on devnet, and
   see what the wallet, the DEX page and `TokenLookup` show. Decide the policy — a *warning* at
   registration, never a refusal — and record the decision in §9.
4. **R4 — the irreversibility checklist**, read aloud from `CREATE_YOUR_OWN_CRYPTO.md` §8 with a
   second person, against the exact commands the page prints.

### 4.4 Done when

- R1 and R2 are recorded in §9 with heights, and R1 ran on a `MAINNET`-parameter chain.
- The CLI command, the immutability matrix, the supply-over-time case and the registration-block edge
  are tests, not guide steps.
- The lookalike decision is written down, and the warning (if one is chosen) ships with a test.
- The guide's §8 checklist matches the shipped commands exactly. A mismatch there is a documentation
  bug in the release that is about to be frozen.

## 5. Gate 3 — IP banning for selected blacklisted countries

**Today there is nothing.** `grep -rin 'geo|country|sanction|ofac|kyc|aml'` over `src/`, `deploy/`
and `docs/` returns no rule of this kind — the hits are `ProofAccepted`, `yaml` fences matching
`aml`, and unrelated prose. What does exist is the *identity primitive* and the edge:

- `sccp.node.abuse.client_identity()` already decides "which client is this": the socket peer, or the
  rightmost `X-Forwarded-For` entry **only** when the socket peer is in `forwarded_allow_ips()` and
  `SCCP_TRUST_PROXY` is set. That is exactly the trust rule a country header needs.
- `deploy/explorer/Caddyfile` terminates TLS for `proofofchess.com` and `app.proofofchess.com` on a
  stock `caddy:2-alpine` image, behind a GCP firewall.

### 5.1 Where the rule can live

| Layer | Mechanism | What it sees | How it is bypassed | Cost |
| --- | --- | --- | --- | --- |
| WAF/CDN (Cloudflare or equivalent) in front | a country expression, plus the `CF-IPCountry` header to the origin | the client IP as the edge sees it | direct-to-origin traffic unless the VM's firewall refuses everything that is not the CDN | a new dependency in the request path, and a DNS/ACME move — see `docs/operations/TLS_AND_DNS.md` for how much that costs today |
| Caddy | a `@blocked` matcher with a GeoIP module | the client IP at the terminator | the stock `caddy:2-alpine` build has **no** GeoIP support, so this means an `xcaddy` image; and the node port is still open unless the firewall closes it | one custom image and a build pipeline |
| Node | a middleware beside `RequestGuard`, keyed on `client_identity()` | whatever the socket, or the trusted proxy, says | VPN and Tor; the node port must be closed at the firewall anyway | an afternoon plus tests; the trust-proxy plumbing already exists |
| Relay | the same middleware | the relay's clients | — | mirror of the node |

Two of the four are needed for a real answer: the edge for the browsers, and the node (or the
firewall in front of it) for everyone who never loads a page. A rule at the edge alone is a
suggestion, because `:8645` answers HTTP directly unless something refuses that path first.

**The chain must never know.** Not in `NetworkParams`, not in `rules_hash`, not a block-validity
rule: a node that refuses an HTTP request is not forking, a node that refuses a block is. The
architecture test `tests/architecture/test_module_graph.py` already forbids `chain/` importing
`node/`, which is the mechanical half of that guarantee.

### 5.2 The data problem, stated rather than hidden

- Geo-IP is approximate. A VPN, a Tor exit, a mobile carrier's egress or CGNAT moves the answer, and
  IPv6 allocation makes block granularity far worse than IPv4's. The honest wording for the terms is
  *best-effort restriction by network origin* — it does **not** identify a person, a residence or a
  nationality.
- So this is one control among several — with §6's screening and the terms of service — and it should
  never be described as the thing that satisfies an obligation. Writing that down is part of the gate.
- **Header trust.** `CF-IPCountry` (or any country header) is evidence only from the edge. Read it
  only when the socket peer is in `forwarded_allow_ips()`, exactly as `client_identity()` already
  does for `X-Forwarded-For`; a caller who reaches the port directly must never be able to claim a
  country. The reverse — trusting the header from anyone — is a one-line bypass.

### 5.3 The list is not in this repository

It is a deploy-time input (`SCCP_DENY_COUNTRIES=…`, parsed like `SCCP_FORWARDED_ALLOW_IPS` already
is), supplied by counsel, reviewed on a recorded cadence, and changed without a release. No country
is named on this page on purpose: naming one here would turn a legal decision into a code constant
that nobody re-reads.

### 5.4 Response shape

- `451 Unavailable For Legal Reasons` with a short, true body ("not available in your region"), not
  a `403` — a 403 reads as "you, specifically", and a client has to invent a reason for it.
- The wallet and the CLI must render a 451 as a server-side restriction, never as a bad key.
- One log line per denial carrying the **country code only**, not the IP. A per-IP denial log is a
  location database that nobody asked for and a liability if it leaks.

### 5.5 Done when

- The chosen layers are wired: the edge for the public names, and the node (or a firewall rule in
  front of it) for `:8645`.
- A test pins that a country header from an untrusted peer is ignored, and that a trusted one denies
  with 451 and the message above.
- The denial path never touches consensus: `rules_hash` is unchanged, the field is not in
  `NetworkParams`, and `tests/architecture/test_module_graph.py` still passes.
- Counsel's list, its source and its review date are in §9, and the terms of service state the
  best-effort limitation from §5.2 in the same words.

## 6. Gate 4 — sanctioned wallet screening on the bridge

The requirement, as asked for:

1. Screen the counterparty's wallet on the bridge.
2. If the screening provider's **credits are exhausted**, allow the trade with a warning.
3. If the provider is **down**, fall back to a pinned, hardcoded sanctioned-wallet list — refuse a
   hit, allow a miss with a warning.

That is a deliberate fail-open design, and §6.3 argues it rather than assuming it.

### 6.1 Where it hooks

Screening is a policy layer in the node and the clients, never in a block. Every place value can move
towards a counterparty is listed, because screening only at publish is a gap a user can walk through
by changing an address at the next step.

| Point | Code | Addresses to screen |
| --- | --- | --- |
| Publish an order | `POST /v1/orders` (`node/api/defi.py:66`), `sccp bridge sell` | the maker's SCCP address and its ETH beneficiary |
| Take an order | `POST /v1/orders/{id}/takes` (`node/api/defi.py:79`), `sccp bridge take` | the taker's SCCP address and the ETH address the ETH leg will pay |
| Lock the ETH leg | `sccp bridge eth-lock`, the web Bridge page (EIP-1193) | the beneficiary address, which is where the ETH actually goes |
| Claim | `sccp bridge eth-claim`, `sccp bridge claim` | re-screen both sides: a claim is where value moves |
| Cancel / refund | `POST /v1/orders/{id}/cancels`, `sccp bridge eth-refund` | the refund destination — cheap, and it closes the "publish clean, refund dirty" path |

On-chain `htlc_lock` and `htlc_claim` are **out of scope**: they carry hashes and SCCP addresses, not
ETH addresses, and a permissionless chain cannot refuse a transaction because of who sent it. A
screening layer that blocks HTTP is not a consensus rule, and must not become one.

### 6.2 The degradation ladder

One function, one return value, five rows. The caller must always be able to say *why*.

| Provider | Credits | Pinned list | Outcome | Response | Log fields |
| --- | --- | --- | --- | --- | --- |
| reachable | available | — | hit → **refuse**; miss → allow | `403`, `screening: {"status": "denied"}` | last 6 of the address, provider verdict |
| reachable | exhausted (`402`/`429`/quota header) | — | **allow with warning** | `200`, `screening: {"status": "degraded", "reason": "credits"}` | count + reason + the address tail |
| unreachable / timeout | — | hit | **refuse** | `403`, `screening: {"status": "denied", "reason": "pinned_list"}` | address tail, `offline` |
| unreachable / timeout | — | miss | **allow with warning** | `200`, `screening: {"status": "degraded", "reason": "unavailable"}` | address tail, `offline` |
| not configured | — | — | on `mainnet`, the bridge **does not start** (`configured: false`); on devnet and testnet it runs as today | `503` from the bridge routes | startup line |

The warning is not decoration. It has to reach the person: a banner on the Bridge page, a printed
line from the CLI (`sccp bridge sell|take`), and the same sentence in both — *"wallet screening is
unavailable, this trade was not screened against the live sanctions list."*

The last row is the only one whose answer is "no bridge". `EthEnvironment.configured` today means
"an ETH contract is set" (`bridge/config.py`); a mainnet node that sets `SCCP_ETH_HTLC_CONTRACT`
while leaving screening unset should keep the routes answering `503` rather than quietly trading.
Devnet and testnet are exempt so that the guides in §3 keep working without a provider account.

### 6.3 Why fail open, argued

Refusing when the provider is unavailable is the tempting answer and the worse one:

- **The blocked party is already escrowed.** A taker who has locked ETH and is refused at the claim
  step does not get a clean "try later" — the HTLC timelock is running. Fail-closed converts a vendor
  outage into a real loss for an ordinary user, which is the opposite of what the control is for.
- **The list that matters is published.** Enforcement actions name specific addresses; those are
  exactly what the pinned list carries. The live provider adds recency for a *newly* designated
  address, and that gap is measured in days, not seconds.
- **It is a policy exposure, not a chain defect.** A missed screen during an outage is a compliance
  event with a logged reason; a frozen bridge is a liveness event affecting everyone.

So the residual risk is stated, not hidden: *during a provider outage or an exhausted credit
balance, a counterparty on a non-published sanctions list can complete a trade.* That sentence
belongs in `THREAT_MODEL.md` §6 as a residual beside the other accepted ones, and in this page's
§9 log with the date it was accepted.

### 6.4 The pinned list

- **Location and shape.** A JSON file with the repo's other data (`data/`, beside `seeds.json`), a
  flat array of lowercase `0x…` addresses plus `source` and `synced_at` fields. Lowercase because
  `bridge/config.py` already normalises ETH addresses to lower for exactly this reason.
- **Provenance.** Regenerated from the regulator's published export, never typed by hand, and never
  edited during an incident — an incident gets a regeneration, with the date bumped.
- **Pinned by a test.** `tests/unit/test_sanctions.py` holds the SHA-256 of the file and a spot-check
  of its length and normalisation, so a silent edit fails CI. The test is what makes "hardcoded" mean
  *reviewed* rather than *stale*.
- **No real person's address in tests.** The degraded-path tests use a synthetic entry in a fixture
  list; the repository never carries a live designation as test data.
- **Freshness is visible.** `synced_at` is served in `GET /v1/bridge` so an operator can see how old
  the fallback is without reading the repo.

### 6.5 The disclosure this creates

Screening sends a counterparty's address to a third party. That is a new trust edge and it belongs
in `THREAT_MODEL.md` §2 (the asset: counterparty linkability) and §4/§6 (the edge: the screening
provider), with: no full address in the node log, no batching beyond one lookup per action, a
contract with a stated retention limit, and one sentence in the Bridge page explaining that the
counterparty address is checked against a sanctions list.

### 6.6 Done when

- A provider and a contract exist, and the ladder in §6.2 is implemented as **one** function with
  five tested outcomes: hit, miss, credits exhausted, provider down with a list hit, provider down
  with a list miss.
- `screening` is in the response schema for both degraded reasons, and the same sentence reaches the
  web banner and the CLI.
- The pinned list is generated, pinned by digest, and served with `synced_at`.
- The residual in §6.3 is written into `THREAT_MODEL.md` §6, and the acceptance is logged in §9.
- A manual run on Sepolia with a synthetic entry in a *test* copy of the list: refused at publish,
  refused at `eth-lock`, and the degraded paths exercised by pointing the config at an unreachable
  host and at a provider stub that reports zero credits.

## 7. Gate 5 — verify the SLH-DSA dependency, then decide

This gate has a **deadline** rather than a date: it is answered at the parameter freeze (§2), because
that is the last moment the answer is a parameter edit instead of a migration. It costs ten minutes.

### 7.1 The check

```bash
.venv/bin/python -c "import cryptography; print(cryptography.__version__)"
.venv/bin/python -c "from cryptography.hazmat.primitives.asymmetric import slhdsa"   # ImportError today
.venv/bin/pip index versions cryptography                                           # what is released
```

Then the upstream state, which is the part a local import cannot tell you: whether the two pull
requests that add signing (#16141) and ACVP vectors (#16142) have merged, whether a release is cut,
and whether that release is blocked on an unreleased OpenSSL 4.0 / rust-openssl.

### 7.2 State on 2026-12-09

Recorded once, in `THREAT_MODEL.md` §6 and `docs/design/PQ_MIGRATION.md` §1, and not repeated as
fresh news in four documents:

- `cryptography` 50.0.2 (this venv) and 51.0.1 both expose `mldsa` and `mlkem`, and no `slhdsa`.
- #16141/#16142 are open, unreviewed, with no milestone, and pinned to an unreleased OpenSSL.
- The binding is therefore **in flight** — not "unscheduled", which is what an earlier draft of §6
  said, and the difference matters because "unscheduled" invites the question "why not schedule it".

### 7.3 The decision rule

| What is true at the freeze | What to do |
| --- | --- |
| A **released** wheel imports `slhdsa`, its ACVP vectors pass, and there are ≥ ~6 weeks of runway before the freeze | Take the leg **before** genesis. It is a parameter edit: scheme byte `0x02` is already reserved and refused (`PROTOCOL.md` 10.5), so the migration starts from a fixed identifier instead of address v2 + keyfile v3 + a `rules_hash` change + dual-verify + five clients in lockstep |
| Released, but days old, or no published vectors | Proceed on `0x01`. The leg is a priced migration (`PQ_MIGRATION.md`) |
| Nothing released, or still blocked on OpenSSL | Proceed on `0x01`. The re-check date goes in §9 |

Two rules that keep the first row from becoming an impulse: do not adopt on release day (one soak
release first — a days-old signing API is a bad thing to pin identity bytes to), and cross-check a
32-byte SLH-DSA-128s public key against `@noble/post-quantum/slh-dsa`, which is already in the
browser bundle, before trusting the Python binding.

### 7.4 Done when

The check was run at the freeze, its output pasted into §9, and the decision recorded with the hash
it produced — either "`0x01`, migration scheduled" or "`0x02` folded into genesis, hash regenerated".

## 8. The go/no-go record

The record is one page, and each line names the artefact that proves it. If a line has no artefact,
the answer is *no*.

1. Genesis regenerated from a clean checkout; `scripts/make_genesis.py --check` green; the hash
   reproduced independently by a second person (mainnet `0c513d62…` when this page was written).
2. Onboarding policy published: the bootstrap window and the protocol-owned reserve, with no private
   key or custodian handoff (`ONBOARDING.md` §5/§8; `BOOTSTRAP.md` is pre-11/30 history).
3. §7 answered, with dated evidence.
4. §3, §4, §5 and §6 closed — or the bridge ships disabled and the record says so.
5. External review and the `EthHtlc` audit closed, findings published.
6. The soak report with its numbers in `CAPACITY.md` §4, including a `k_max` block.
7. The economics model published, with the minimum-roster break-even (`A-19`).
8. Runbooks rehearsed and timed, with the times written down.
9. The decision itself: signed, dated, and naming the alternative that was rejected — including
   "remain testnet-only", which is a legitimate outcome of this page.

## 9. Decision log (append-only)

| Date | Gate | Decision | Evidence |
| --- | --- | --- | --- |
| 2026-12-09 | 5 — PQ dependency | Genesis ships on `0x01`; the SLH-DSA leg is a priced migration, re-checked at the freeze | `THREAT_MODEL.md` §6, `PQ_MIGRATION.md`, `META_ANALYSIS_12_9_26.md` §7 P1 |
| 2026-12-16 | standing gate withdrawn — `A-18` custodian handoff | Not a gate: the premine and template keys were removed on 2026-11-30; the onboarding reserve is protocol-owned with no private key | `genesis/mainnet.json`, `ONBOARDING.md` §5/§10, `META_ANALYSIS_12_9_26.md` §4 |
| — | 1–4, and the eight in §2 | open | — |

Append a row the day a gate closes. Do not rewrite an old row when a decision is reversed; add a new
one and let the reversal be visible.

## 10. What this page is not

- **Not legal advice.** The countries (§5.3) and the lists (§6.4) come from counsel. The numbers in
  §5.2 are the reason a lawyer owns them and the repository does not.
- **Not an audit.** §3.2 names what has not been reviewed; closing it means paying someone.
- **Not normative.** Nothing here changes `PROTOCOL.md`. Every rule on this page is enforced off-chain
  and can be changed without a release, which is the property that keeps a policy layer from becoming
  a fork.
- **Not the whole picture.** These are the blockers this page knows about. `IMPLEMENTATION_PLAN.md`
  §2.4 is still the roadmap, `META_ANALYSIS_12_9_26.md` §7 is still the backlog, and
  `THREAT_MODEL.md` §6 is still the list of assumptions that are not theorems.
