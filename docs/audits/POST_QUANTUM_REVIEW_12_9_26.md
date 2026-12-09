# Post-quantum review — 2026-12-09 (the Anthropic module-lattice result)

| | |
| --- | --- |
| **Reviewer** | Cline (AI-assisted review), steered by the project owner |
| **Date** | 2026-12-09 |
| **Target** | commit `8f2509a` (branch `timeout-tweaks`), version `0.74.0` |
| **Question** | Anthropic published a lattice result; does SCCP's encryption and signing need anything added to be *truly* post-quantum? |
| **Scope** | `crypto/pq.py`, `crypto/keys.py`, `crypto/address.py`, `crypto/wallet.py`, `protocol/models.py`, `chain/{tx,state_tree,finality}.py`, `protocol/{verification,clocks,drand}.py`, `node/p2p.py`, `docs/design/{PROTOCOL,THREAT_MODEL}.md` |
| **Method** | Primary sources only for the claim (IACR ePrint metadata and the two follow-up papers), then a read of every signature and hash call site in this tree. The press framing was not used to decide anything |
| **Status** | As reviewed against `0.74.0`: findings only, nothing edited. Appendix A records what `0.75.0` did with each one — PQ-02, PQ-03, PQ-04, PQ-05 and PQ-06 are closed; PQ-01 is recorded as accepted risk with a written trigger, because no released `cryptography` wheel exposes SLH-DSA |

## 1. What was actually published

| Paper | What it is |
| --- | --- |
| *Galactic quasi-polynomial quantum algorithms for integral and module lattices* (Anthropic; a 540-page, 160,666-line Lean 4 monograph) | The result. A five-stage quantum reduction giving **quasi-polynomial** running times for Module-SIS and search Module-LWE over power-of-two cyclotomic rings of degree `n = 2^a` and module rank `k` |
| ePrint [2026/3153](https://eprint.iacr.org/2026/3153) (Komissarov) | Machine-checked complexity audit. The headline `2^(c·k^8·⌊log2 n⌋^2)` bound relaxes a monomial inequality; eliminating it tightens the certified bound to `2^(c·(k^4·⌊log2 n⌋^2 + k^8))`, and for growing rank `k(n) = ⌊√log2 n⌋` the proof drops from `2^O(log^6 n)` to `2^O(log^4 n)` |
| ePrint [2026/3212](https://eprint.iacr.org/2026/3212) (Tehrani, Buchanan, Lemoudden) | Reproducibility and resource analysis. The prescribed quantum route **did not complete** even on the paper's own toy LWE example `(s,e) = (1,-2)`. A rank-1 instantiation needs ≥`3.29×10^14` logical qubits; a coset register alone ≥`8.69×10^9`; the rank-3 toy needs a Gaussian sampling instance of rank ≥`131,841` |

**What it says.** Module-LWE and Module-SIS are not quasi-polynomially hard *in the worst
case as the module rank grows*. Before this, the working belief was that the quantum
best-possible attack on these problems was exponential, so "lattice schemes are
post-quantum" rested on that gap. There is now a proof that the gap is at most
quasi-polynomial. That is a genuine, formal, asymptotic weakening of the exact assumption
ML-DSA is built on.

**What it does not say.** It is **not a break of anything deployed**, on three
independent grounds:

1. It is quasi-polynomial, not polynomial. `2^(c·log^4 n)` still beats every classical
   attack asymptotically, but it is not Shor's algorithm for lattices and it does not
   reduce lattice security to a solved problem.
2. The Module-LWE theorem only applies **above an explicit degree threshold**
   `n_0(k) = 2^(6k(2⌊log2(6k)⌋+14))`. For ML-DSA-65 (`k = 6`, `n = 256`) that threshold is
   `n_0 ≈ 2^864`; the deployed `n = 256` is not merely below it, it is 856 bits below it.
   Paper 2026/3153 states the point outright: FIPS 203 and FIPS 204 parameter sets "lie
   orders of magnitude outside the applicable asymptotic regime".
3. Even setting the threshold aside, at deployed sizes the bound is vacuous. ML-DSA-65 is
   `n = 256, k = 6`, so the headline exponent is `c·6^8·8^2 ≈ c·1.07×10^8` — a bound of at
   least `2^10^8`, which is far worse than the ~`2^192` core-SVP design target it is
   supposed to attack. A bound that says "at most 2^(100 million)" says nothing about a
   192-bit target.

So the honest summary: **the asymptotic justification for lattice-based post-quantum
schemes got weaker; no concrete parameter set got broken; the resource requirements are
astronomical even for a toy.** Press coverage reported an algorithm that "can break two
widely used" schemes (e.g. *The Guardian*, 2026-11-30); the sources themselves do not
support that reading at deployed parameters.

## 2. What SCCP's post-quantum guarantee rests on today

| Surface | Scheme | Broken by a CRQC alone? | Broken by a *classical* lattice break? |
| --- | --- | --- | --- |
| Transactions, certificates, results, checkpoints, bridge orders | hybrid Ed25519 + ML-DSA-65, conjunctive (`crypto/pq.py`) | No — the ML-DSA half holds | No — the Ed25519 half holds |
| Seat moves, clock receipts, gossip envelopes | Ed25519 only, anchored (`protocol/clocks.py`, `node/p2p.py`) | Not usefully, given the anchors (see PQ-06) | No |
| Address | full 32-byte SHA-256 digest, version-1 program (`crypto/address.py`) | No (128-bit preimage margin) | No |
| State root / commitments | SHA-256 binary radix trie (`chain/state_tree.py`) | No | No |
| Keyfile at rest | scrypt `N=2^17` + AES-256-GCM (`crypto/wallet.py`) | No (128-bit post-Grover) | No |
| Epoch beacon | drand quicknet, BLS12-381 (`protocol/drand.py`) | **Yes**, in principle (see PQ-03) | No |
| ETH bridge leg | secp256k1 + keccak on the Ethereum side (`contracts/EthHtlc.sol`) | Yes, by construction — already disclosed | No |

The identity is already single-scheme and fail-closed: a version-1 address, a short
signature, or a backend without ML-DSA is a typed error, not a fallback (`PROTOCOL.md`
10.5). That part is right, and the Anthropic result does not change it.

## 3. Findings

### PQ-01 — The hybrid has one post-quantum family, and a lattice break is the gap (High value, high cost)

**Evidence.** `crypto/pq.py` composes Ed25519 and ML-DSA-65. `THREAT_MODEL.md:126` already
says the quiet part: "Breaking ML-DSA-65 (or its implementation) is the only way in; the
curve is young". The Anthropic paper attacks the assumption under ML-DSA-65 specifically —
module lattices. It does not touch Ed25519.

That produces three worlds, and the third is the interesting one:

| Adversary | Ed25519 half | ML-DSA-65 half | Result |
| --- | --- | --- | --- |
| Cryptographically relevant quantum computer | Broken (Shor) | Holds | Account safe |
| Classical module-lattice break | Holds | Broken | Account safe |
| Quantum computer **plus** a feasible module-lattice algorithm | Broken | Broken | **Nothing holds** |

The hybridisation is not useless — it genuinely covers the first two rows, which is more
than most chains have. But it is a hedge across *two* assumptions that both fail in row
three, because by row three the Ed25519 half is already dead for an unrelated reason.
ML-DSA-65 carries 100% of the post-quantum load. The Anthropic result moves row three from
"would require an unthinkable algorithm" to "there is a formal quasi-polynomial algorithm,
only the constants and the threshold are unknown". That is a residual risk worth writing
down, and it is *not* currently written down as such.

**Smallest change.** Two options, in order of preference:

1. **Add a third, hash-based leg — SLH-DSA (FIPS 205)** — as a new scheme. Security would
   then rest on SHA-256 preimage/collision resistance only: the most conservative
   assumption in deployed cryptography, needing no new mathematical structure. The layout
   follows the existing self-describing discipline:
   `0x02 || ed25519(32) || mldsa65(1952) || slhdsa128s(32)` = 2017-byte public key, and
   `0x02 || ed25519(64) || mldsa65(3309) || slhdsa128s(7856)` = 11,230-byte signature
   (22,460 hex). That fits `max_tx_bytes = 131_072` (`config.py:918`) with room to spare.
   Cost: 3.3× the signature bytes on every transaction, slow SLH-DSA signing, a new address
   version, keyfile version 3, and the `src/web` mirror. **This is only affordable because
   the chain is pre-genesis**, which is exactly why it is worth deciding now rather than in
   2027.
2. **If (1) is declined, record it as accepted risk with a named trigger** — see PQ-02.
   Cheaper, and honest.

**Blocker to note.** `cryptography 50.0.2` in this venv exposes `mldsa` and `mlkem` but
**no `slhdsa`** (verified: `import cryptography.hazmat.primitives.asymmetric.slhdsa` raises
`ModuleNotFoundError`, and `backend.slhdsa_supported` does not exist). The browser bundle
already ships `@noble/post-quantum/slh-dsa`, so the web side is ready and the Python side
is not. That asymmetry is a reason to wait for pyca support rather than to hand-roll
SPHINCS+ — a hand-written hash-based signature in consensus code is precisely the kind of
crypto a reviewer should refuse.

### PQ-02 — The residual risk and its revisit trigger are not stated (Medium value, low cost)

**Evidence.** `THREAT_MODEL.md:126` and `WHITEPAPER.md:2098` name "breaking ML-DSA-65" as
the only path in, and stop there. No sentence says what the project would do if a lattice
algorithm improved, and there is no trigger an operator could watch.

**Smallest change.** Extend those two rows with the assumption (worst-case Module-LWE/SIS),
the 2026 asymptotic result, the fact that deployed parameters sit 856 bits below the
theorem's threshold, and an explicit trigger — *"if a peer-reviewed algorithm makes
Module-LWE feasible at `n = 256, k = 6`, or a concretely-instantiable quasi-polynomial
variant appears, freeze value-bearing issuance and ship address version 2"*. A documented
upgrade condition is worth more than a scheme swap nobody has evaluated, and it costs one
paragraph.

### PQ-03 — The epoch beacon is the one place a CRQC buys a protocol advantage (Medium value, low cost)

**Evidence.** `protocol/drand.py` verifies drand quicknet with a BLS12-381 pairing. Pairings
fall to Shor exactly as ECDSA does, so an adversary with a CRQC can forge any round's
signature. The beacon chooses openings, colours and pairings (`protocol/pairing.py`), so a
forged round is a forged matchup. The `THREAT_MODEL.md:67` quantum row lists only "forge a
spend or a seat's signature", so this vector is unlisted.

**What limits the damage.** The beacon is mixed with per-epoch commit-reveal nonces from the
roster, so forging drand removes the *free bit* rather than handing over the draw; and a
beacon outage is already a liveness dependency the design accepts. This is a
bias-and-grinding vector, not a fund-theft vector.

**Smallest change.** Add a quantum row for the beacon to `THREAT_MODEL.md`, noting that the
drand leg is classical and that `seal_bits = 0` networks (testnet, devnet) rehearse the
no-drand path.

### PQ-04 — Hash margins are stated for preimage but not for collision (Low value, low cost)

**Evidence.** `crypto/address.py:9-11` correctly reasons that the *untruncated* SHA-256
digest keeps 128-bit preimage security under Grover, and `PROTOCOL.md:991` repeats it. That
is right. What is not stated anywhere is the collision story: generic quantum collision
search is `~2^(n/3) ≈ 2^85` for SHA-256, not `2^128`, and the state tree's security is
exactly a collision-resistance claim (`chain/state_tree.py:38` hashes
`depth || nbits || prefix || left || right`).

**Honest qualification.** Brassard–Høyer–Tapp needs on the order of `2^(n/3)` *quantum
memory*, which is far harder than `2^(n/3)` time; this is why NIST does not require longer
hashes on account of Grover/BHT. So the correct action is not to change the hash — it is to
write the distinction down, so a future move to SHA-512/384 or SHA-3 is a documented
decision rather than a surprise finding.

**Smallest change.** One table row in `THREAT_MODEL.md`: SHA-256 gives 128-bit
preimage/2nd-preimage under Grover and ~85-bit collision subject to BHT's quantum-memory
cost, so the state root relies on that memory hardness rather than on 128-bit collision
resistance.

### PQ-05 — At-rest encryption is already post-quantum-correct; the KDF is the only soft spot (Low value, informational)

**Evidence.** `crypto/wallet.py` is scrypt `N=2^17, r=8, p=1` (128 MiB per guess) +
AES-256-GCM, with a 12-character passphrase floor, and the docstrings already reason about
harvest-now-decrypt-later and Grover (`wallet.py:149-162`, `PROTOCOL.md` 10.5). AES-256
under Grover is a 128-bit key search, the right margin; AES-128 would have been 64 bits and
would have been wrong.

**Gap.** Nothing to change in the cipher. The residual is that scrypt is a *classical*
memory-hard function: against a quantum guesser the workload is Grover over the passphrase
with a memory-hard inner function, so effective security is
`min(128-bit AES, passphrase entropy/2)`. The docstring's "usability floor, not an entropy
proof" already says this. Leave the design; state the `min()` if the passphrase policy is
ever revisited.

**Also worth noting.** This is the *only* encryption in the protocol. There is no encrypted
memo, no encrypted DEX order, and no ML-KEM anywhere. If transport or payload
confidentiality is ever added, ML-KEM-768 is available in this `cryptography` build — but it
is **module-lattice again**, kin to ML-DSA rather than a hedge against it. The genuinely
orthogonal choice for transport is the `X25519MLKEM768` hybrid group at the TLS terminator
(`node/run.py:130` passes `ssl_certfile`/`ssl_keyfile` to uvicorn), not a new in-protocol
scheme.

### PQ-06 — The Ed25519-only streams hold up; the anchoring argument should be recorded as verified (informational, no change)

I re-derived the claim in `PROTOCOL.md` 8.5 and `THREAT_MODEL.md:127`, because it is the one
place where a classical signature sits on a consensus path:

- Moves and receipts are Ed25519 (`protocol/models.py:305`, `:363`), so a CRQC can forge
  them directly.
- A result is accepted with one missing signature only on two paths: `checkmate` +
  `move_evidence`, or `time_forfeit` + `clock_evidence` (`protocol/verification.py:344-363`).
- Both paths call `verify_move_evidence` / `verify_clock_evidence`
  (`verification.py:437`, `:458`), which require a `StreamCheckpoint` whose witness quorum
  is **hybrid**-signed (`protocol/clocks.py:598-640`, `:736`, `:856`).

So forging a move signature cannot produce a root that any honest witness will hybrid-sign,
and a CRQC that cannot break ML-DSA cannot mint the checkpoint. **The design holds.** The
residual is the one already documented: a colluding honest-looking witness quorum can still
fabricate a flag. Worth moving this reasoning from "implied by two sections" to an explicit
test name so it is not re-litigated every audit — `tests/unit/test_pq.py` is the natural
home.

## 4. What not to change

- **Do not swap ML-DSA-65 for ML-DSA-87 as "more post-quantum".** It is the same
  module-lattice assumption at a bigger parameter set: 2592-byte public key and 4627-byte
  signature (+33%/+40%) for zero diversification. If PQ-01 is declined, this buys nothing
  against the actual threat.
- **Do not add Falcon or ML-KEM to the identity as a hedge.** Falcon is NTRU lattices,
  ML-KEM is Module-LWE — all the same family the paper addresses. Diversification means
  leaving the family: hash-based or code-based.
- **Do not hand-roll SPHINCS+/SLH-DSA** to work around the missing pyca module. If PQ-01 is
  taken, wait for `cryptography` to ship it, or pin a reviewed binding.
- **Do not touch the current signature layout, address version, or keyfile version** in
  response to this result. Deployed parameters are not affected (threshold `2^864`; bound
  `2^10^8`; the toy example is not even computable), and the fail-closed single-scheme
  design is a strength.

## 5. Recommended order

1. **PQ-02** — write the trigger into `THREAT_MODEL.md`. One paragraph, closes the "what do
   we do if lattices fall" question, needed regardless of anything else.
2. **PQ-03, PQ-04** — the two missing threat-model rows (beacon, collision margin).
3. **PQ-06** — name the anchoring test, so the Ed25519 streams stop being re-litigated.
4. **PQ-01** — decide *before genesis* whether address version 2 carries a hash-based leg.
   It is the only finding that changes bytes on the wire, and the only one whose cost rises
   sharply once there is a chain to migrate.
5. **PQ-05** — no action beyond the `min()` note if the passphrase policy is revised.

The one-line answer to the question that prompted this review: **nothing needs to change to
stay safe against the result as published, but the project is not "truly" post-quantum in
the conservative sense, because its entire post-quantum guarantee is one lattice scheme —
and pre-genesis is the cheapest moment it will ever have to add a hash-based leg.**

## Appendix A — What 0.75.0 did with these findings

| Finding | What landed | Where |
| --- | --- | --- |
| **PQ-01** (hash-based third leg) | **Not shipped; recorded as accepted risk with a written trigger.** Both legs are still Ed25519 + ML-DSA-65 under scheme byte `0x01`. The enabling condition was checked rather than assumed: `cryptography` 51.0.1 — the newest release — still ships `mldsa.py` and `mlkem.py` only, with no `slhdsa` module and no `backend.slhdsa_supported`. Hand-rolling SPHINCS+ in consensus code stays refused (§4), so this is a blocked fix, not a declined one | `THREAT_MODEL.md` §6 |
| **PQ-02** (no revisit trigger) | Closed. §6 gains four assumption rows — module-lattice hardness at `n = 256, k = 6` with the `2^864` threshold and the vacuous `~2^(c·1.07e8)` bound, the one-family concentration, the Ed25519 anchoring, and the hash margins — plus an explicit **Post-quantum revisit trigger** paragraph. The quantum rows in §4 and in WHITEPAPER 16.4 point at it | `THREAT_MODEL.md` §4, §6; `WHITEPAPER.md` 16.4 |
| **PQ-03** (drand is quantum-forgeable) | Closed. The quantum adversary in §2 now includes Shor on the BLS12-381 pairing, and a §4 row states what that buys and what it does not: the beacon's free bit and the grinding seal work prices, not a spend, a result or finality weight | `THREAT_MODEL.md` §2, §4 |
| **PQ-04** (collision margin unstated) | Closed. §4 has a row, §6 states the margin, and PROTOCOL 10.5 now separates the 128-bit *preimage* claim an address makes from ~`2^85` BHT collision search, which is memory-bound rather than free | `THREAT_MODEL.md` §4, §6; `PROTOCOL.md` 10.5 |
| **PQ-05** (the keyfile residual is a `min()`) | Closed as a docstring, no behaviour change: `MIN_PASSPHRASE_CHARS` states `min(128, entropy/2)` and that scrypt stays a classical memory-hard function, so the passphrase carries everything below the AES cap | `crypto/wallet.py` |
| **PQ-06** (anchoring was implied, not tested) | Closed as tests. `test_a_quantum_forgery_of_the_ed25519_half_cannot_anchor_evidence` shows that the Ed25519 half of a genuine hybrid signature — a *valid* Ed25519 signature over the exact checkpoint payload — cannot stand in for a quorum signature; `test_a_classical_witness_key_cannot_anchor_evidence` shows a raw 32-byte key cannot contribute; `test_the_anchor_itself_is_the_hybrid_blob` pins the 3374-byte format and the quorum | `tests/unit/test_pq.py` |

What did **not** change, deliberately: the signature layout, the address version
(`1`), the keyfile version (`2`), `HYBRID_SCHEME_ID`, `max_tx_bytes`, and every
consensus rule. The review's conclusion was that nothing deployed is broken by
the 2026 result; 0.75.0 does not act as though something were.


