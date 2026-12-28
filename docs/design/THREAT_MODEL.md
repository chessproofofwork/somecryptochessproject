# Threat model

This document states what the network protects, who attacks it, which code
implements each mitigation, what remains exposed, and what is deliberately out
of scope. It describes the code in this repository, not an aspiration: every
"implemented" claim names the module and the test that proves it. The forward
work that would reduce the residual risks is tracked in
[`IMPLEMENTATION_PLAN.md`](IMPLEMENTATION_PLAN.md).

> **Bond-free (current).** The chain no longer uses capital bonds to defend
> against Sybil identities or equivocation: `min_bond`, `clock_witness_bond` and
> `min_timeout_bond` are zero on every shipped network (see
> [`NO_BOND.md`](NO_BOND.md)). Where a row below names a miner or witness bond as
> a mitigation, the current mechanism is *identity by availability* (a seat is an
> account that committed availability and revealed its nonce), *finality by
> settled wins* (`max(finality_min_weight, wins)`, with the floor at `0` on
> mainnet and testnet, so a seat that has won nothing carries no weight), and
> *burning unvested rewards* plus a ban on equivocation. The residual risks those
> rows describe are largely unchanged: a free identity still buys no finality
> weight until it wins games, and self-play still costs the compute it always
> did.

Scope: devnet and testnet as they exist today, with mainnet parameters used only
where the difference matters (real engines, seal difficulty). The DEX and bridge
rows cover the SCCP chain on every network plus the Ethereum leg the bridge
observes -- Anvil chain 31337 on devnet, Sepolia 11155111 on testnet -- which is
an external system with its own threat model.

---

## 1. Assets

1. **Block rewards and fees.** Subsidy and fees are the only issuance; nobody may
   mint outside the coinbase and the mempool.
2. **Ledger integrity.** No inflation, no double spend, no unsigned state change.
   Every transaction is signature-checked against the sender's registered key
   (`chain/tx.py`), and node state is rebuilt from validated blocks and
   snapshots (`chain/chain.py`, `chain/storage.py`).
3. **Uniqueness of games.** A `game_hash` or `match_id` may be credited once
   (`chain/state.py` registries), so a win cannot be replayed or reused across
   forks before its checkpoint is final.
4. **Fairness of matchmaking.** No opponent shopping, no self-pairing by choice,
   no matchmaker discretion over who plays whom (`protocol/pairing.py`).
5. **Wallet keys and miner identity.** Keys are the only authority to move funds
   or claim wins (`crypto/`, `wallet/`).
6. **Network liveness.** Blocks keep being produced while some peers are down,
   lying, or spamming.
7. **Honest miners' time.** Verification is expensive; an attacker must not be
   able to make honest nodes burn unbounded CPU on garbage.
8. **DEX integrity.** Reserves and LP shares are consensus state: no swap may pay
   out more than the curve allows, no deposit may mint shares out of proportion,
   and no transaction may redeem more than it owns (`chain/dex.py`).
9. **Bridge atomicity.** An ETH<->ZQWX swap either settles both legs or refunds
   both, without any party holding the other's asset (`chain/tx.py` HTLC types,
   `contracts/EthHtlc.sol`).

## 2. Adversaries

| Adversary | Capability assumed | Primary goal |
| --- | --- | --- |
| **Lazy miner** | Signs two seats' certificates, fabricates the PGN | Free rewards without play |
| **Self-play miner** | Runs both seats, weakens the loser | Legal proofs that earn without competing honestly |
| **Sybil pair** | Many funded identities, one operator | Guaranteed wins against itself |
| **Colluding cartel** | Several strong miners sharing wins | Dominate issuance |
| **Matchmaker** | Operates the relay | Censor, reorder, lie about pairings |
| **Node** | Serves blocks and proofs | Feed invalid data, eclipse peers, withhold evidence |
| **Reorg attacker** | Mining power plus timing | Rewrite history, double-claim a game |
| **DoS attacker** | Network flood, oversized payloads | Stall blocks, exhaust node CPU |
| **Quantum attacker** | A cryptographically relevant quantum computer (Shor on Ed25519 and on the drand BLS12-381 pairing), plus, in the worst case, a feasible module-lattice algorithm | Forge a spend, a seat's signature or a beacon round |
| **Block-ordering trader** | Builds or buys a block position, watches the mempool | Profit from *including* a swap and trading around it; ordering inside the block is priced uniformly, so the intra-block edge is gone |
| **Counterparty trader** | The other side of an HTLC swap | Leave a leg locked, withhold the ETH claim until the SCCP refund height, or refuse to reveal |

The design goal is **cost parity**: cheating should cost at least as much as
competing honestly. It is not "cheating is impossible".

## 3. Trust boundaries

- **Keys.** One scheme: hybrid Ed25519 + ML-DSA-65 per account
  (`crypto/pq.py`). A bech32 address is a version-1 program over the full 32-byte
  digest of the 1985-byte key blob (`crypto/address.py`), and a transaction needs
  a signature whose Ed25519 and ML-DSA-65 halves both verify. Match
  certificates, results and stream checkpoints are hybrid-signed; moves, clock
  receipts and gossip use the Ed25519 half and are anchored by a hybrid-signed
  commitment (`PROTOCOL.md` sections 8.5 and 10.5), so a quantum attacker must
  break ML-DSA-65 to forge anything that moves value or reputation.
- **Relay.** The relay schedules games and signs clock receipts, but it cannot
  move funds or mint proofs. A proof is valid without the relay being online.
- **Chain.** Consensus-critical validation is deterministic and engine-free:
  signatures, registries, bond arithmetic, coinbase vesting. No engine runs inside
  validation, and no engine verdict is a consensus rule; how well the chess was
  played is not a fact about the record (`PROTOCOL.md` section 9.2).
- **DEX.** There is no admin key, no oracle and no privileged market maker: a pool
  is addressed by its asset pair, its fee is the network's `dex_fee_bps`, and only
  the integer functions in `chain/dex.py` decide what a swap, deposit or
  redemption pays. The assets it can hold are exactly the ones `/v1/params`
  defines, so "which token is this" never depends on a third party's list.
- **Bridge, SCCP leg.** HTLC records are consensus state; the node holds no
  Ethereum key, and a claim needs a hybrid signature from the beneficiary as well
  as the preimage.
- **Bridge, Ethereum leg.** `EthHtlc.sol` is the counterparty: its security
  assumptions are Ethereum's (an unaudited contract, secp256k1, keccak), and a
  swap is only as strong as that leg. The node reads it through operator-configured
  JSON-RPC (`sccp.bridge.config`), which is a trust boundary for *observing* a
  lock, not for moving funds -- the timelock and the preimage are what settle it.
- **Order book.** Off consensus and unsyndicated: the node's in-memory book is a
  convenience, any party can mirror it, and losing it costs a re-post. Orders carry
  no funds, so censoring one denies a trade, not an asset.

---

## 4. Attack → mitigation → residual risk

| Attack | Mitigation (code) | Residual risk |
| --- | --- | --- |
| Fabricated game without a certificate | `verify_win_proof` requires both seat signatures over the certificate, the beacon-selected opening, a legal PGN, and matching `game_hash`/`plies` (`protocol/verification.py`, `tests/unit/test_verification.py`) | A fabricated game that is *legal and co-signed* is out of scope (that is self-play, below) |
| Sybil pairing | The bond prices each identity and the beacon decides who meets whom, so an operator cannot choose to meet itself (`protocol/pairing.py`) | Pairing is unpredictable, not diverse: a split operator still meets itself when the beacon selects it, and nothing in consensus measures shared ownership or steers away from a rematch (WHITEPAPER.md 10.5) |
| Opponent shopping | Commit-reveal beacon selects opening and pairing; every node recomputes it, and on mainnet and testnet it is mixed with a pinned drand round (`protocol/beacon.py`, `protocol/pairing.py`, `chain/block.py: _check_drand`) | A colluding roster still controls the reveal nonces; drand removes the *free bit* but not the smaller bias that needs seal work to exploit, and testnet (`seal_bits = 0`) rehearses the path without that property. On a drand network an outage is a liveness dependency: boundaries wait for the round |
| Matchmaker censorship | Any node recomputes matchups from the beacon; miners may submit proofs earned elsewhere | Liveness still needs *some* relay |
| Rematch farming between two seats | Not mitigated in consensus. `pair()` is a pure function of the roster, beacon and round, so two seats the draw puts together play, and `verify_pairing` recomputes exactly that, which is why a relay and a block always agree (`protocol/pairing.py: pair`, `protocol/verification.py: verify_win_proof`, `tests/unit/test_pairing.py`) | Two colluding identities can farm the same pair as often as the beacon draws them, bounded by the per-epoch quota, the bond and the cost of the second engine. Earlier revisions carried a cooldown window in the epoch roster and steered pairs away from it; that was removed because the window was one more input a relay and a block had to agree on (PROTOCOL.md 7, WHITEPAPER.md 10.4) |
| A relay pairs a match consensus will not settle | The relay pairs from the epoch record's roster, the beacon and the round -- every input `pair()` reads -- so `verify_pairing` recomputes the list a relay produced instead of refusing it (PROTOCOL.md 7, `tests/unit/test_pairing.py: test_verify_pairing_accepts_exact_match_and_rejects_tampering`) | A relay can still deliver a matchup it invented; the game then fails to settle and the relay lost a round. Pairing reads nothing a relay could know and the chain could not: the funder/subnet/ASN projection that used to steer it was removed along with the registration `endpoint`, and the opponent-cooldown window that replaced it is gone too (PROTOCOL.md 7, WHITEPAPER.md 10.5, 13.3) |
| Loser stalls to deny a win | Clocks auto-flag, receipts are signed, an unpaid `timeout_claim` has a dispute window, and finalising settles the win for the claimant *without charging the staller*: the flagged seat loses the game and earns nothing, and `finalise_claim` touches neither its unvested reward nor its `miner_stats.wins` -- the reward forfeit and weight reset are equivocation-only (`PROTOCOL.md` 10.4, 12.6). The block that finalises pays the witness quorum `witness_time_forfeit_share_bps` of its own subsidy (`protocol/clocks.py`, `chain/timeout.py: finalise_claim`, `chain/block.py: _apply_proof`) | Needs available witnesses (the relay refuses to pair below quorum); see forged timeout. Stalling is self-punishing only -- it burns the staller's own epoch quota and wall-time, which is the single relay round it griefs |
| Forged timeout or baseless dispute | Receipt signatures, monotonic plies, a witness quorum whose seats must predate the epoch they sign for (`chain/state.py: active_witnesses`, `PROTOCOL.md` 8.4), and a `timeout_dispute` that must carry the exact next signed move plus a witness-signed `MoveReceipt` and hybrid checkpoint. The dispute locks `timeout_dispute_bond`; the claimant can answer with flag evidence whose receipt arrived no later than the move receipt, burning the bond, and a match allows only one claim attempt (`chain/timeout.py`, `PROTOCOL.md` 10.4) | A colluding quorum of *standing* witnesses can still fabricate a flag or a move receipt; buying the quorum inside the epoch it certifies is not possible (audit H-06). A claimant who never answers lets a disputed claim die even if the dispute was baseless, but its bond is returned only after the answer window |
| Replayed game | `game_hash`/`match_id` registries, proof-id uniqueness, registries rebuilt on reorg (`chain/state.py`, `chain/tx.py`) | A game can be reused on a competing fork before its checkpoint is final |
| Self-assigned or inflated Elo | Ratings are not consensus state: no block field, transaction or route accepts a rating, and the node replays settled proofs with Glicko-2 (`ratings.py`, `node/service.py: ratings`, `tests/unit/test_ratings.py`) | Two colluding seats can trade wins and inflate each other; a rating measures results, not intent, and is provisional until 10 games |
| drand endpoint unavailable, stale or lying | A boundary block requires the round its own history derives, and the pinned verifier checks the signature before it is mixed in; the node caches verified rounds and serves them at `/v1/drand/{round}`, and the miner never falls back to a drand-less beacon (`node/drand.py`, `chain/block.py`) | Liveness: while no round can be fetched the boundary stalls (safe, visible, recoverable once quicknet publishes). A wrong or forged round is rejected, not adopted |
| Invalid block | Full validation on receipt and on replay, headers-first sync (`chain/block.py`, `chain/chain.py`, `node/service.py: sync_from`, `node/p2p.py: plan_sync`) | A bug in validation code; tested, not proven absent |
| A fee the sender cannot pay, used to write an unreadable state | `validate_transaction` requires the sender's spendable balance to cover `tx.fee` for every type the applier debits it for, in one place rather than per type, and `apply_transaction` repeats the check and raises `StateError` instead of recording a debt; `Account` refuses a negative balance, and a snapshot holding one from an older build is a cache miss that replay repairs (`chain/tx.py: validate_transaction`, `::apply_transaction`, `chain/state.py: Account`, `chain/storage.py: _cached_state`) | A chain that ran before the rule names `balance_invariant_height` in its `NetworkParams`, so a debt left in its history is repaired at that block by `State.repair_negative_balances` (applied before the block's transactions, so every node clamps the same account at the same height). Until the upgrade block, such a chain carries the debt it was built with |
| Quantum forgery of a spend | Every address is a version-1 program over the full 32-byte digest, every transaction signature must have both Ed25519 and ML-DSA-65 halves verify over the same scheme-tagged txid, and there is no classical path to fall back to (`crypto/pq.py`, `crypto/address.py`, `chain/tx.py`, `tests/unit/test_pq.py`) | Breaking ML-DSA-65 (or its implementation) is the only way in; the curve is young, its implementation surface is larger than Ed25519's, and one lattice family carries the whole post-quantum load. The 2026 quasi-polynomial module-lattice result does not reach deployed parameters -- section 6 states its threshold, the vacuous bound at `n = 256`, and the revisit trigger (audit PQ-01, PQ-02) |
| Quantum forgery of a game result or clock | Certificates and results are hybrid-signed, and the result payload carries `move_commitment`; refused-checkmate and flag evidence carry a witness-quorum hybrid checkpoint over the folded stream (`protocol/commitments.py`, `protocol/clocks.py`, `chain/timeout.py`, `tests/unit/test_commitments.py`, `tests/unit/test_clocks.py`) | A colluding witness quorum can still fabricate a flag; per-ply signatures stay Ed25519 and are only as good as the checkpoint that anchors them |
| Quantum forgery of the epoch beacon | The beacon mixes a pinned drand quicknet round with per-epoch commit-reveal nonces from the roster, and every node derives the required round from its own history before the signature is mixed in (`protocol/drand.py`, `chain/block.py: _check_drand`, `protocol/pairing.py`) | The drand leg is BLS12-381, which Shor breaks, so a quantum attacker can forge a round. That removes the beacon's *free bit* and re-opens the grinding seal work prices, but it buys no spend, no result and no finality weight: the roster nonces and the recomputed history still bound the draw. Testnet and devnet run `seal_bits = 0` and rehearse the no-drand path (section 6, audit PQ-03) |
| Quantum collision search against the state root | Every commitment is SHA-256 over a domain tag and canonical JSON, and the address keeps the complete 32-byte digest rather than a truncation (`chain/state_tree.py`, `crypto/address.py`, PROTOCOL.md 10.5) | Grover gives the 128-bit *preimage* margin the design claims, but generic collision search is ~`2^(n/3) ≈ 2^85` and needs that much quantum memory (Brassard-Høyer-Tapp), so the state tree relies on that memory hardness rather than on 128-bit collision resistance. Recorded, not mitigated: NIST does not lengthen hashes for Grover or BHT (section 6, audit PQ-04) |
| Cheap proofless fork (heartbeat abuse) | A block earns the `k * WIN_UNIT` chess term only when it carries its `k` proofs, so a heartbeat earns seal work alone; a proofless block must carry exactly one transaction (`chain/difficulty.py: earned_block_work`, `chain/block.py: _check_proof_count`) | Seal work is the only barrier below the finality checkpoint: the required transaction can be one the miner pays to itself, so it adds no real cost (16 bits per block on mainnet, 0 on devnet/testnet, where history is valueless). A finalised checkpoint refuses a conflicting branch, but until 2/3 of bonded weight attests the tip can still reorg (`chain/finality.py`, whitepaper 16.5) |
| Long-range reorg | A 2/3 bonded-weight epoch-boundary checkpoint is final and `Chain` refuses a conflicting heavier branch below it; `slash_equivocation` burns a signer that attested two hashes | A checkpoint needs enough bonded roster seats online to reach quorum; below it the chain reports a finality lag and remains cumulative-work only |
| A registered token bought as cheap block quota, chain work or finality weight | Only standard chess is weighed, and a weighed proof is a standard-chess win by the miner that seals the block, so a custom token's proof -- C960's included -- fills no quota slot and earns no chain work: `weighed_proofs` is the one count, `BlockHeader.proofs_settled` commits it, and `earned_block_work`, the proof-count retarget and `light/headers.py` all read that same number, while `finality.eligible_weights` weighs `miner_stats.wins - miner_stats.token_wins`. A custom token's time-forfeit witnesses are paid out of that token's own mint, never out of ZQWX, and its mint splits between the sealer and the proofs' winners rather than reaching any weight (`chain/block.py: weighed_proofs, witness_forfeit_payouts, token_reward_payouts`, `chain/difficulty.py: earned_block_work`, `chain/finality.py: eligible_weights`, `tests/unit/test_registered_token.py`, `tests/unit/test_chain_finality.py::test_a_token_win_carries_no_finality_weight`) | The token itself is still the registrant's rules: a mate-in-one token mints a cheap token, which is what a permissionless registration means, and its win is a win on the leaderboard (`miner_stats.wins`) though not a vote. A sealer may carry a stranger's token proof and is paid `token_settlement_share_bps` of that token's mint for it, so token play is permissionless on both sides and no token is ever a consensus parameter. Finality weight is only as strong as the roster, and on devnet/testnet a `finality_min_weight` floor above zero can still carry a token-only seat to the floor's weight |
| Weak or deliberately losing engine | The subsidy is paid only to the winner of a valid proof, so a bad engine simply loses and earns nothing; no rule inspects move quality (`chain/block.py`, `chain/difficulty.py`) | A colluding pair can still trade legal wins; that is self-play, priced by the bond and by pairing diversity, not by a quality verdict |
| Self-play collusion | Both seats need a bond and a funded entry; pairing prefers identity-diverse opponents (`protocol/pairing.py`) | Per bond the pair earns what a median honest miner earns, with no variance; v1 has no mechanism that separates "lost on purpose" from "lost badly" (PROTOCOL.md 9.2) |
| Swap sandwich inside one block | Every swap for a pool in a block clears at one price, computed from the block's start-of-block reserves and the block's swap totals; `min_amount_out` still binds per order, and an order below its floor is cancelled (`chain/tx.py: plan_swaps`, `chain/dex.py: clear_pool`) | A miner can still choose *which* swaps to include, and can trade in a neighbouring block. The auction removes the intra-block ordering profit, not the value of seeing the mempool (BIG_PICTURE 6.2) |
| Watching an order in the mempool before its block | An optional commit-reveal pair: `swap_commit` publishes `H("sccp/v1/swap-commit", order, salt)` and an expiry, and the later salted `swap` is the only reveal, matched by recomputing the digest from its payload (`chain/dex.py: swap_commitment`, `chain/tx.py: _validate_swap`, `State.swap_commits`) | The commitment still names its sender, and the reveal is an ordinary `swap` from that address, so the trade is public from its block on. A trader who commits and never reveals hides the terms permanently but pays a fee and trades nothing. Two transactions also make the timing window longer, so this hides what is traded, not that something is |
| Replaying a reveal, or revealing a commitment twice | The reveal consumes its record (`_apply_swap` pops it) and the digest covers the sender, pool, side, size, floor and deadline, so the same order cannot execute twice and no other terms can be substituted (`chain/tx.py: _validate_swap`, `tests/unit/test_swap_commit.py`) | A node holding a reveal in its mempool learns the order before the block, exactly as for a public swap; the privacy is only about what reached a *miner* first |
| Commitment spam or unbounded commitment state | A commit costs a fee and carries `expires_at_height` in `(height, height + 1,000]`; `State.expire_swap_commits` prunes records at the start of the first block past their expiry, so the mapping is bounded by the last 1,000 blocks of commits (`chain/block.py: apply_block_body`) | An attacker can still fill 1,000 blocks of capacity with digest-sized records at the fee price; the cost is the same as filling it with any other small transaction |
| Stale swap executed after a mempool delay | `deadline_height` must lie within `[height, height + 1,000]`, so an order that sat too long is invalid rather than repriced; the price it does execute at is its block's single clearing price (`chain/tx.py: _validate_swap`, `MAX_SWAP_DEADLINE_BLOCKS`) | A client that never re-signs simply loses its fee and nonce when its order expires unfilled |
| Pool rounding or an empty first deposit | `swap_output`, `added_shares` and `removed_amounts` round in the pool's favour, a zero-share deposit and a zero-output swap are rejected, and each operation recomputes reserves so `k` cannot decrease (`chain/dex.py`, `tests/unit/test_dex.py`) | No per-block `k` invariant is re-checked, so a future edit to those four functions is not caught by a sweep as well as by the unit tests |
| LP position theft or a fake LP asset | Shares live in `Pool.shares` against `total_shares`; only the holder can burn them, they are not transferable, and no transaction type moves them (`chain/dex.py`, `chain/state.py`) | None identified: an LP position cannot leave the pool, so it also cannot be used as collateral |
| HTLC preimage theft | On SCCP a claim needs the beneficiary's own hybrid signature plus the exact preimage, so a leaked secret cannot redirect funds; on Ethereum `claim` is permissionless but always pays the recorded beneficiary (`chain/tx.py`, `contracts/EthHtlc.sol`) | The secret is public once either leg is claimed, which is the point: the counterparty uses the same preimage on the other chain. The race is over *timing*, not ownership |
| HTLC lock griefing or a stuck leg | `htlc_refund` is signed by the payer and valid only at or after `timelock_height`; a claim after that height fails (`chain/tx.py`) | A payer who never refunds strands their own funds only; the counterparty's leg has its own timelock and its own refund path |
| Forged or replayed bridge order | Orders and takes are hybrid-signed and verified like a transfer, carry `nonce` and `expiry`, bind both addresses, and one order accepts exactly one take (`bridge/orders.py`, `tests/unit/test_bridge_orders.py`) | The book is off consensus and in memory: a restart drops it and a node operator can censor an order by not relaying it |
| A take that locks the maker for years | `EthHtlc.lock` refuses a timelock more than `MAX_TIMELOCK` (7 days) away, `verify_take` refuses an ETH leg more than `MAX_ETH_TIMELOCK` (the same 7 days) away, and `NodeService.submit_take` refuses an SCCP height that outlives the ETH leg by less than the bridge's margin; both clients apply the same week before they sign, `sccp bridge take` against the timestamp it was given and the explorer's `lockEth` against the wall clock (`contracts/EthHtlc.sol`, `bridge/orders.py`, `bridge/eth.py: check_eth_timelock`, `node/service.py`, `web/src/lib/eth.ts: checkEthTimelock`, `test_bridge_orders.py`, `unit/cli/test_bridge.py`, `web/src/lib/bridge.test.ts`) | A taker can still fill an order with a week-long lock; the maker can publish a fresh order, and the grief costs the taker real capital for the whole week |
| A take that funds no ETH leg, or a hundred of them | `eth_tx_hash` is only the taker's word, so a node with `SCCP_ETH_RPC_URL` and `SCCP_ETH_HTLC_CONTRACT` set reads the lock back before admitting the take and refuses a receipt that is too shallow, not from the taker, or not the maker's terms (`node/service.py: _verify_take_lock`, `bridge/eth.py: verify_lock_receipt`). Independently of any endpoint, a take is capped per taker at `MAX_TAKES_PER_TAKER`, expires with its ETH leg, and is retired from the book the moment a block claims or refunds its lock (`bridge/orders.py: take`, `::retire_swaps`, `node/service.py: _retire_settled_takes`) | A node with no endpoint relays a take it cannot disprove -- consensus must not depend on a third-party RPC -- so the maker's wallet is what must check before locking ZQWX. What a stuck take can still cost is the maker's time, not the order: the take expires, and a claim or refund retires it immediately |
| Withdrawing another maker's order, or a maker withdrawing a taken one | A cancel is hybrid-signed by the order's own maker over `H("sccp/v1/order-cancel", {network, order_id, maker_sccp})`, the route refuses a cancel that names a different order than its URL, a taken order is refused because the taker's ETH is already locked against it, and a relayed cancel is deduplicated by an id that covers the signature so a forger cannot burn it (`bridge/orders.py: withdraw`, `node/service.py: cancel_order`, `node/p2p.py: object_id_of`, `tests/unit/test_bridge_orders.py`) | A node that never received the cancel keeps listing a withdrawn order, and a partitioned node can still let it be taken: a cancel is only as final as the book it reaches |
| Suppressing a transaction, proof or peer advertisement by pre-sending it | A gossip object's dedupe id binds the signature that makes it valid — `sha256(txid + signature)` for a transaction, the whole signed proof for a proof, `sha256(cancel_id + signature)` for a cancel — and the id is recorded only after the object is applied, so a refused forgery cannot make the genuine article look like a duplicate; `/v1/gossip` also spends the write guard's token and runs behind its own two-at-a-time limiter (`node/p2p.py: object_id_of`, `node/service.py: handle_gossip`, `node/api/node.py`, `tests/unit/test_gossip.py`) | A node that already applied the object still drops a repeat, which is the point of the cache; and an attacker on the path between a sender and all of its peers can still drop the envelope outright — deletion is not something a dedupe id can defend against |
| Peer-table slot exhaustion / SSRF by gossiped URL | A `peer` envelope is applied only from a sender whose key this node can verify, the URL is validated (`http`/`https`, no credentials, query or fragment, no private/loopback/link-local/unspecified/mapped/zoned literal), untrusted peers are capped per host and per /24 or /64, and only operator-named (`--peer`, `--peer-file`) peers are trusted and relayed to; untrusted entries expire and are evicted before trusted ones (`node/p2p.py: peer_bucket`, `node/service.py: apply_gossip`, `tests/unit/test_gossip.py`, `tests/unit/test_peer_hardening.py`) | A registered identity can still advertise a public host that later disappears; it costs a table slot until it ages out, and the node never dials a gossiped URL |
| SSRF or eclipse through seed-list discovery | Discovery is off by default (`--discover`), every seed address is checked, one non-global answer refuses the whole name, the connection is pinned to a vetted address with `Host` and SNI preserved, redirects and `trust_env` are off, and discovered peers are untrusted (`node/discovery.py`, `node/service.py: HttpPeerClient` pinning, `tests/unit/test_peer_hardening.py`) | An operator who enables it inherits the seed list's liveness and the domain's DNS security; a compromised seed points the node at an attacker's *public* host until the operator removes it |
| Request-body flood, write flood, or CPU exhaustion by proof replay | A pure-ASGI body cap refuses an oversized request before parsing (2 MiB, 32 KiB for a transaction, 384 KiB for a proof), a per-client token bucket guards every write route including `/v1/gossip`, a second bucket guards the two light-client proof reads (each is a trie walk or a body hash, so a `GET` is not cheap), proof replay and gossip application each run two-at-a-time behind their own `anyio` limiter, and the mempool is bounded by bytes, per sender and per proof (`node/app.py`, `node/abuse.py`, `node/api/node.py`, `node/api/light.py`, `chain/mempool.py`, `tests/unit/test_api.py`, `tests/unit/test_gossip.py`, `tests/unit/test_chain_mempool.py`) | The limits are per client address: a caller with many addresses gets many buckets (bounded at 4096 tracked), and one valid co-signed proof still costs a full replay. The read bucket is deliberately generous (50/s, burst 200) because an honest wallet syncs, then asks for proofs in a loop |
| Rewriting a transcript or relay store on disk | Both writers create the temporary file `0600` inside a `0700` directory and rename it into place (`protocol/transcript.py`, `miner/matchmaker.py`, `tests/unit/test_transcript.py`, `tests/unit/test_relay_flow.py`) | A same-UID process can still rewrite them: this defends against other local users, not against a compromised service account |
| Malicious Ethereum contract call | `EthHtlc.sol` has no owner, no proxy and no upgrade path; `claim` checks the preimage, `refund` checks the depositor and the timelock, and the lock rejects stray ether (`contracts/EthHtlc.sol`, `contracts/test/EthHtlc.t.sol`) | The contract is unaudited; the audit and a static-analysis run are open gates for mainnet |

The attacks above are exercised by:

| Attack | Test |
| --- | --- |
| Fabricated short mate / no certificate | `tests/unit/test_verification.py::test_missing_opponent_signature_fails` |
| Duplicate game or replayed match | `tests/unit/test_verification.py::test_seen_hashes_are_rejected`, `::test_replayed_match_id_fails` |
| Transcript tampering | `tests/unit/test_verification.py::test_tampered_pgn_fails`, `tests/unit/test_transcript.py::test_certificate_signatures_verify_and_reject_tampering` |
| Engine version mismatch | `tests/unit/test_transcript.py::test_certificate_signatures_verify_and_reject_tampering` |
| Withheld reveal | `tests/unit/test_beacon.py::test_epoch_reveals_detects_withholding_and_orphans` |
| Stalling loser, forged receipt, late or baseless dispute | `tests/unit/test_clocks.py`, `tests/unit/test_chain_timeout.py` (`test_a_dispute_requires_a_witness_signed_receipt_and_checkpoint`, `test_the_claimant_can_answer_a_baseless_dispute_and_slash_its_bond`, `test_one_claim_attempt_per_match`) |
| Refused checkmate | `tests/unit/test_clocks.py::test_refused_checkmate_needs_a_hybrid_checkpoint`, `tests/unit/test_commitments.py` |
| Witness equivocation | `tests/unit/test_chain_timeout.py::test_an_equivocating_witness_loses_its_bond` |
| Quantum forgery of a spend | `tests/unit/test_pq.py::test_a_transaction_signature_is_always_hybrid`, `::test_signing_refuses_a_classical_keypair`, `::test_a_classical_signature_is_a_schema_error`, `::test_a_classical_key_cannot_be_encoded` |
| Quantum forgery of a result or clock | `tests/unit/test_pq.py::test_the_dual_scheme_plumbing_is_gone`, `tests/unit/test_clocks.py::test_move_evidence_validates_order_authorship_and_commitment`, `tests/unit/test_chain_timeout.py` |
| Cheap proofless fork | `tests/unit/test_chain_chain.py::test_a_proofless_branch_cannot_outrun_a_proof_branch`, `tests/unit/test_chain_block.py::test_a_proofless_block_earns_only_its_seal_work`, `::test_a_proofless_block_carries_exactly_one_transaction` |
| A registered token as cheap quota, chain work or finality weight | `tests/unit/test_registered_token.py::test_an_isolated_chain_will_not_fill_its_quota_with_a_token`, `::test_the_upgrade_height_rejects_the_body_it_inherited`, `::test_a_registration_and_its_proof_settle_in_the_same_block`, `tests/unit/test_chain_finality.py::test_a_token_win_carries_no_finality_weight` |
| Swap below the floor, empty deposit, over-redemption | `tests/unit/test_dex.py::test_an_order_below_its_limit_is_cancelled_not_failed`, `::test_two_swaps_in_one_block_pay_the_same_price_whatever_their_order`, `::test_remove_liquidity_rejects_more_than_the_sender_owns`, `::test_pool_rejects_an_unordered_or_unbalanced_book`, `::test_the_pure_dex_helpers_cover_zero_and_invalid_inputs` |
| Pool reserve/share tampering in state | `tests/unit/test_dex.py::test_pools_are_committed_by_state_root_and_snapshots`, `::test_duplicate_pool_and_unknown_asset_are_refused` |
| HTLC claim after the timelock, refund too early, wrong preimage | `tests/unit/test_bridge.py::test_a_wrong_preimage_is_rejected`, `::test_claim_is_impossible_once_the_timelock_is_reached`, `::test_refund_returns_the_escrow_only_after_the_timelock`, `contracts/test/EthHtlc.t.sol` |
| Forged, expired or replayed bridge order; a second take | `tests/unit/test_bridge_orders.py` |
| A ten-year ETH leg in a take | `tests/unit/test_bridge_orders.py::test_the_node_refuses_a_take_that_would_lock_the_maker_for_years`, `::test_take_validation_rejects_every_malformed_field`, `tests/unit/test_bridge_eth.py::test_a_lock_is_refused_before_it_is_sent_when_its_timelock_is_out_of_bounds`, `contracts/test/EthHtlc.t.sol::test_a_timelock_beyond_the_cap_is_rejected` |
| A cancel from another key, after a take, or at another order's URL | `tests/unit/test_bridge_orders.py::test_the_node_refuses_a_cancel_from_another_key_or_after_a_take`, `::test_the_node_routes_withdraw_an_untaken_order_with_the_makers_signature`, `tests/unit/test_gossip.py::test_a_cancel_id_binds_the_signature_so_a_forger_cannot_burn_it`, `::test_a_relayed_cancel_that_cannot_apply_is_a_no_op` |
| A take with no funded ETH leg, a per-taker take flood, or a take outliving its swap | `tests/unit/test_bridge_orders.py::test_the_node_refuses_a_take_whose_eth_leg_does_not_check_out`, `::test_a_node_without_an_eth_endpoint_relays_a_take_it_cannot_check`, `::test_a_block_that_settles_an_htlc_retires_the_take_it_filled`, `::test_a_take_lapses_with_its_eth_leg_and_frees_the_order`, `::test_one_taker_cannot_hold_the_whole_book_hostage`, `::test_a_closed_htlc_retires_the_take_and_a_fill_retires_the_order`, `tests/unit/test_bridge_eth.py::test_verify_lock_receipt_refuses_an_eth_leg_that_is_too_shallow_to_be_final` |
| A fee the sender cannot pay | `tests/unit/test_chain_tx.py::test_a_fee_the_sender_cannot_cover_is_refused_and_never_recorded_as_debt`, `::test_the_fee_rule_switches_on_at_the_height_its_upgrade_names`, `tests/unit/test_chain_state.py::test_a_debt_is_repaired_to_zero_and_then_round_trips`, `tests/unit/test_chain_block.py::test_the_fee_upgrade_forgets_a_debt_at_the_height_it_names`, `tests/unit/test_chain_storage.py::test_a_snapshot_holding_a_debt_is_dropped_and_the_blocks_still_load` |
| Gossiped peer URL as an SSRF or table-slot attack | `tests/unit/test_gossip.py::test_peer_urls_are_validated_before_they_reach_the_table`, `::test_a_peer_envelope_from_an_unknown_sender_is_refused`, `::test_a_peer_envelope_may_advertise_a_private_host_only_from_an_operator`, `::test_record_failure_survives_a_full_table` |
| Oversized body, write flood, unbounded mempool | `tests/unit/test_api.py::test_an_oversized_request_body_is_refused_before_it_is_parsed`, `::test_the_write_routes_are_rate_limited_per_client`, `::test_the_proof_routes_are_rate_limited_per_client`, `::test_a_body_proof_hashes_one_body_per_request`, `tests/unit/test_chain_mempool.py::test_the_byte_cap_refuses_a_transaction_the_pool_cannot_hold`, `::test_pool_pressure_evicts_the_cheapest_whole_queue_and_then_stops`, `::test_the_proof_pool_is_bounded_and_accounts_for_removals` |
| Transcript or relay store written world-readable | `tests/unit/test_transcript.py::test_transcript_storage_round_trips`, `tests/unit/test_relay_flow.py::test_relay_restart_preserves_pending_matches_and_transcripts` |
| A wallet signing the DEX and HTLC payloads the chain expects | `tests/unit/test_wallet_dex.py`, `tests/unit/test_wallet_htlc.py` |

`make adversarial` runs `pytest -m adversarial` over the remaining adversarial
cases. None of them concerns move quality: that layer was removed, and
`PROTOCOL.md` section 9.2 records why.

---

## 5. Attack trees

### 5.1 Free reward without play

```
Goal: a coinbase for a game nobody played
├── Forge a proof
│   ├── No certificate → rejected: verify_win_proof needs both seat signatures
│   ├── Certificate from participants, PGN from elsewhere
│   │   ├── Opening is not the beacon's pick → rejected
│   │   ├── PGN does not replay / wrong game_hash / wrong ply count → rejected
│   │   └── Two seats co-sign a lie → self-play, not fabrication
│   └── Reuse a previous game → rejected: game_hash/match_id registries
└── Publish a weak-but-legal proof
    ├── It pays only if it wins → the winner is paid and the loser is not, so a
    │   bad engine earns nothing and a strong one is rewarded
    └── Two seats colluding → self-play, 5.2
```

Mitigation shape: legality is cheap and decidable, so it is checked inline.
Move quality is neither cheap nor decidable from the record — a deliberately
lost game and a badly played one are the same bytes — so v1 does not pretend to
arbitrate it (`PROTOCOL.md` section 9.2).

### 5.2 Farm issuance with a self-play pair

```
Goal: collect the subsidy without competing against strangers
├── Bond both seats
│   └── both must be registered, funded and seeded; the cost is two bonds
├── Engineer a decisive game
│   └── legal: a game where one seat loses is a valid proof either way
├── Beat the pairing
│   ├── Pairing is the beacon's: an operator cannot choose an opponent, only
│   │   hold identities and hope the draw meets them
│   └── residual: nothing measures shared ownership, so a split operator that
│       gets drawn against itself wins both ends and pays two bonds
└── Try to have the win invalidated by quality
    └── no such mechanism: a proof is valid if it replays (PROTOCOL.md 9.2)
```

Residual: per bond the pair earns the median honest return, with zero variance.
v1 accepts that and does not pay anyone to adjudicate intent.

### 5.3 Buy a fork with heartbeat blocks

```
Goal: replace history without playing chess
├── Mine a proofless block at every height
│   ├── Skip the k proofs → allowed only with exactly one transaction
│   ├── Claim k * WIN_UNIT of chess work anyway
│   │   └── rejected: work is credited by proofs carried, so the block earns
│   │       its seal work alone (difficulty.earned_block_work)
│   └── Fold the pool into one proofless block to starve the next boundary
│       └── rejected: a proofless block carries exactly one transaction
├── Let the hash tie-break favour the proofless branch
│   └── no longer applies: at equal height a branch carrying proofs is heavier
└── Grind a long cheap branch anyway
    └── residual: it still costs seal work per block (16 bits on mainnet), and
        it cannot cross a finalised checkpoint; below that checkpoint the tip
        remains cumulative-work only (16.5)
```

### 5.4 Inflate a rating

```
Goal: appear stronger than the games support
├── Write a rating into a transaction or block
│   └── rejected: there is no such field; a rating is not consensus state
├── Submit a rating to the node
│   └── rejected: there is no POST route; /v1/ratings is derived on demand
├── Edit the explorer's copy
│   └── no effect: the page renders the node's replay of the chain, and any
│       other node replays the same proofs to the same numbers
├── Replay an old winning game → rejected: game_hash/match_id registries
└── Collude with a second seat and trade wins
    └── residual: the games are legal, so they count; pairing's identity
        heuristics raise the cost, and the rating is marked provisional
        until 10 settled games
```

---

## 6. Assumptions and verification status

| Assumption | Status | Where |
| --- | --- | --- |
| The reference profile is deterministic across honest nodes | Not a consensus rule any more; the layer was removed. An off-chain indexer still has to pin depth, options and the binary's SHA-256, and NNUE nets are not pinned | PROTOCOL.md 9.2 |
| A proof is valid independently of move quality | Implemented: verification replays the game and checks signatures, the opening, commitments and clocks; it never compares a move to an engine line | `protocol/verification.py` |
| A weak engine earns nothing | Implemented: only a winner's proof is paid, and a win against a weak opponent is still a valid proof | `chain/block.py` |
| Witnesses for timeouts are available and honest enough | Mainnet requires a 3-witness quorum (`PROTOCOL.md` section 10.4) | `chain/timeout.py` |
| A proofless block cannot claim chess work | Implemented: `earned_block_work` credits the `k * WIN_UNIT` term only when the block carries its `k` proofs, and a proofless block must carry exactly one transaction | `chain/difficulty.py`, `chain/block.py` |
| A miner cannot set its own displayed rating | Implemented: the rating is a pure function of settled proofs, with no wire field and no submit route; the node recomputes it from the adopted chain | `ratings.build_ledger`, `node/service.py: ratings` |
| ML-DSA-65 is available wherever a signature is verified | Backend-gated by `cryptography`: verification returns `False` and key generation raises `PQUnavailableError` when the OpenSSL build has no ML-DSA provider, and `node run`, `miner run`, the relay and `devnet up` call `require_pq()` and refuse to start | `crypto/pq.py`, `errors.PQUnavailableError` |
| The browser's ML-DSA-65 agrees with the reference implementation | Pinned by vectors: the public key derived from the master seed is byte-identical to Python's, vitest verifies Python-produced hybrid signatures, and the node accepts browser-signed transactions. The residual risk is supply chain, not cryptography: the bundle trusts `@noble/post-quantum` | `web/src/lib/keys.ts`, `keys.test.ts`, `tx.test.ts` |
| The pinned drand key is quicknet's, and a signature counts only for its round | Implemented: the chain hash and 96-byte G2 public key are constants -- no key is fetched -- and verification requires `e(sig, G2) = e(H(SHA256(u64(round))), pk)`, so a signature from another key or round fails. Four published rounds are pinned in the tests, each checked against `randomness = SHA256(signature)` first. `py_ecc` is the one added crypto dependency; a bug there rejects a valid beacon rather than accepting a forged one | `protocol/drand.py`, `tests/unit/test_drand.py` |
| A DEX swap cannot pay out more than the curve allows | Implemented: reserves are consensus state under the state root, every operation recomputes them with integer maths that rounds in the pool's favour, and the clearing auction never pays a direction more than its reserve plus the opposite direction's input | `chain/dex.py`, `tests/unit/test_dex.py` |
| A swap price is what the user asked for | Implemented: one clearing price per pool per block makes a swap's fill independent of block order, `min_amount_out` cancels an order below its floor, and `deadline_height` refuses a stale one | `chain/tx.py: plan_swaps`, `_validate_swap`; BIG_PICTURE 6.2 |
| An HTLC cannot be claimed by the wrong party or after the timelock | Implemented: claim requires the beneficiary's hybrid signature plus the exact preimage and is void at `timelock_height`; refund requires the payer's signature and the height | `chain/tx.py: _validate_htlc_claim`, `::_validate_htlc_refund`, `tests/unit/test_bridge.py` |
| The Ethereum HTLC contract holds only what it escrows | The contract has no owner, no upgrade path and no way to accept stray ether (`receive()` reverts with `NoEther`), so `lock` is the only inflow and `claim`/`refund` the only outflows. It is **unaudited**, and neither a formal model nor a static-analysis run has been published | `contracts/EthHtlc.sol`, `contracts/test/EthHtlc.t.sol` |
| Module-LWE and Module-SIS are hard at the deployed parameters | **An assumption, not a theorem.** ML-DSA-65 is `n = 256, k = 6`. The 2026 quasi-polynomial quantum reduction for module lattices applies only above `n_0(k) = 2^(6k(2*floor(log2(6k))+14))`, which is ~`2^864` at `k = 6` -- 856 bits above what is deployed -- and its bound at `n = 256` is `~2^(c*1.07e8)`, vacuous against the ~`2^192` core-SVP design target. Neither FIPS 203 nor FIPS 204 parameters lie inside the theorem's regime. The trigger is stated below, and section 4 points to it | `crypto/pq.py`, `docs/audits/POST_QUANTUM_REVIEW_12_9_26.md` (PQ-01, PQ-02) |
| One family carries the whole post-quantum guarantee | **Accepted risk, with the alternative named.** Ed25519 answers only a *classical* lattice break; a quantum computer kills it independently, so ML-DSA-65 alone stands between a CRQC and a spend. A hash-based third leg (SLH-DSA, FIPS 205) would leave the family and need only SHA-256, but `cryptography` 50 and 51 expose `mldsa`/`mlkem` and no `slhdsa`, and a hand-rolled SPHINCS+ in consensus code is refused. `@noble/post-quantum/slh-dsa` is already in the browser bundle, so the web side is ready before the Python side | `crypto/pq.py`, `web/src/lib/keys.ts`, `tests/unit/test_pq.py` |
| The Ed25519 streams are anchored, not trusted | **Implemented and tested.** Moves and clock receipts are Ed25519, but a result may omit one seat signature only through `move_evidence` or `clock_evidence`, and both require a witness-quorum `StreamCheckpoint` whose entries are hybrid blobs. A forged Ed25519 half -- even a valid signature over the exact anchored message -- is refused, and a witness registered with a classical key cannot contribute | `protocol/verification.py`, `protocol/clocks.py: verify_checkpoint_signatures`, `tests/unit/test_pq.py` (PQ-06) |
| SHA-256 hash margins | 128-bit preimage and second-preimage under Grover (address, key derivation) and ~85-bit collision subject to BHT's quantum-memory cost (state root, commitments). Stated rather than mitigated, so a later move to SHA-512/384 or SHA-3 is a documented decision | `chain/state_tree.py`, `crypto/address.py`, PROTOCOL.md 10.5 |

Open items that affect this model:

1. Bonded finality, so a reorg cannot un-slash a miner.
2. Benchmarks for games/minute with mock engines (see the implementation plan);
   published figures are still estimates, not measurements.
3. Measured self-play rate: how often the beacon draws two identities one operator
   funds. The chain cannot answer that -- funding links are derivable off chain
   from `transfer` transactions, which is where an indexer or an operator's own
   reporting belongs (`ECONOMICS.md` section 9.4). No consensus rule reads a
   funding link, and none should.
4. An off-chain quality indexer, if anyone wants a published signal about how
   strong a miner's chess is. It must stay out of consensus (`PROTOCOL.md` 9.2).
5. A commit-reveal swap shipped in 0.48.0 (`swap_commit`, `PROTOCOL.md` 10.8) as
   the opt-in privacy path beside single-price clearing; what remains is a
   private mempool or a threshold encryption of the reveal, if the leak of *who*
   is trading turns out to matter as much as *what*.
6. An external audit of `contracts/EthHtlc.sol` plus a published static-analysis
   run (Slither or equivalent). This gates the bridge's mainnet use.
7. A hash-based third signature leg (SLH-DSA, FIPS 205) once a vetted Python
   binding exists, which is what the revisit trigger at the end of this section
   would act on. `IMPLEMENTATION_PLAN.md` 2.4 carries it as a mainnet-readiness
   decision, because it is cheapest before genesis.

The drand verifier is pinned and now *supplied*: `protocol/drand.py` holds
quicknet's chain key, and on every network with `drand_chain` set, the block that
opens an epoch must carry the round its own median time past derives, which
`connect_block` checks (`_check_drand`) before the signature is mixed into
`B_e`. The residual is the dependency, not the verifier: quicknet is a public
service, so a genuine outage delays an epoch boundary until the round is
published. That is a stall, not a fork -- every node computes the same round
from the same history, so nobody can substitute one -- and the mitigations are
operational: the node's verified round cache and `/v1/drand/{round}` proxy, the
`--drand-url` template for a deployment with no egress, and an alert on the
distance between the tip's required round and the last verified one. Testnet
runs the same path at `seal_bits = 0` to rehearse fetch, carry and check; it
does not rehearse the anti-grinding property, because without seal work a miner
loses nothing by picking the beacon it prefers.

**Post-quantum revisit trigger (audit PQ-02).** The entire post-quantum guarantee
is ML-DSA-65: Ed25519 answers a classical lattice break only, and a quantum
computer kills it independently. The 2026 quasi-polynomial module-lattice result
weakens the asymptotic assumption under ML-DSA without reaching deployed
parameters, so the condition to act on is stated here instead of being left
implicit -- *if a peer-reviewed algorithm makes Module-LWE feasible at
`n = 256, k = 6`, or a concretely instantiable quasi-polynomial variant appears,
freeze value-bearing issuance and move to address version 2 with a hash-based
signing leg.* It is an operational trigger, not a scheduled task: nothing in the
current tree is waiting on scheduled work for it.

**Genesis signature decision (audit PQ-01).** The third leg is **not** in genesis.
0.76.0 ships one scheme, `0x01` (Ed25519 + ML-DSA-65), and the chain does not
wait on any dependency to be released. The audit's question was whether to block
genesis for a hash-diversified identity; the answer taken is to ship on `0x01`
and treat the SLH-DSA leg as a *migration* with a written price
(`docs/design/PQ_MIGRATION.md`), because the alternative was to block a date-free
launch on an upstream release this project does not control -- open PRs, an
unreleased OpenSSL/rust-openssl SLH-DSA dependency, no milestone -- and because a
signing API that shipped weeks ago is not what genesis should pin identity bytes
to.

What that costs, in the four budgets the audit asked for, so the choice is priced
rather than assumed:

| Budget | Cost of the leg |
| --- | --- |
| Wire | FIPS 205 SHA2-128s signatures are 7,856 bytes, so the hybrid blob grows 3,374 → 11,230 bytes (+233%) and the 1 MiB block's signature ceiling falls ~310 → ~93; the fee is a flat floor with no byte term (`chain/tx.py`), so this is *block space*, not a sender charge |
| CPU | 10³–10⁴× the cost of an Ed25519 verification, **unmeasured in this tree**: no vetted Python implementation is installed, and hand-rolling FIPS 205 is refused by `POST_QUANTUM_REVIEW_12_9_26.md` §4 |
| Dependency | No *released* `pyca/cryptography` has `slhdsa` (absent in 50.0.2, 51.0.1 and the 52.0.0-dev1 docs), but it is in flight: maintainer PRs #16141/#16142 (opened 2026-12-06) add `asymmetric.slhdsa` for SHA2-128s -- the parameter set `0x02` encodes -- with NIST ACVP vectors, still blocked on an unreleased rust-openssl/OpenSSL 4.0 SLH-DSA and on review, with no milestone. The wait is therefore one or two `cryptography` releases plus a soak, not days. The browser side already carries `@noble/post-quantum/slh-dsa` |
| Migration | Everything after genesis: address version 2, keyfile version 3, scheme byte `0x02`, `rules_hash` plus an activation height, a dual-verify window, lockstep client releases and 22 references to the literal `3_374` |

Deciding this at the freeze is what keeps the bill small: before genesis the leg
is a genesis-definition edit, after it is all four budgets at once.

**The re-check that can fail.** At the freeze, `IMPLEMENTATION_PLAN.md` 2.4 re-reads
whether a pinned, reviewed binding has landed. If it has, the leg goes into
genesis and this paragraph is replaced by the receipt. If it has not -- the state
on 2026-12-09 -- genesis ships on `0x01` with the decision above recorded, and the
migration playbook is the standing plan. Section 4 of `POST_QUANTUM_REVIEW_12_9_26.md`
owns the "not truly post-quantum" admission this waiver is written against.

The signal to watch is one import, not a mood: a *released* wheel whose
`cryptography.hazmat.primitives.asymmetric.slhdsa` imports, with a
vector-checked SHA2-128s key and signature. If that happens **before** the freeze,
the leg moves *into* genesis, because steps 2 and 3 of the playbook then collapse
into the genesis definition: a parameter edit instead of address version 2,
keyfile version 3, a `rules_hash` change, a dual-verify window and a client
lockstep. If it happens **after** the freeze, the playbook runs as written --
"in flight upstream" is not by itself a reason to hold a hash, and a genesis that
waits on somebody else's release calendar is a genesis that can be postponed
indefinitely.

What 0.76.0 did *not* do is separate: it did not add a second scheme to
`crypto/pq.py`, a dual-verify path, an address version, a keyfile version, or a
`rules_hash` term. Scheme byte `0x02` is reserved and rejected by this release
(`PROTOCOL.md` 10.5, `tests/unit/test_pq.py`), so the migration starts from a
fixed identifier instead of an open question.

## 7. Explicit non-goals

- **Privacy.** Addresses, PGNs, timestamps, pool reserves, HTLC preimages once
  claimed and open bridge orders are public. A DEX trade is
  visible before it settles unless the trader pays for the opt-in commit-reveal
  pair (`PROTOCOL.md` 10.8), which hides the terms until the reveal block and
  still names the address; a symmetric HTLC reveals the secret to both chains.
- **Order-flow protection.** No private mempool: an order's size and floor are
  visible before its block exists unless it was committed first, and a
  commitment identifies the sender and its block. Ordering *inside* a block buys
  nothing, because a block clears one price per pool (BIG_PICTURE 6.2).
- **Resistance to a well-funded attacker playing strong chess.** The goal is that
  cheating costs at least as much as competing; identical strong engines are
  indistinguishable from honest ones.
- **Sybil resistance without stake.** Identity is economic.
- **Human tournament rules.** v1 supports sudden death, increment and delay
  controls; the clock is fixed by the variant token and is not negotiated
  per match.
- **Sub-second trustless clocks.** Consensus verifies witness-signed receipts.
- **Proprietary or modified engines.** Engine builds are identified by SHA-256 but
  not enforced by consensus. A weak or padded engine is not a fault the chain can
  see: it simply loses and earns nothing.
- **Guaranteed liveness under total relay failure.** Proofs are portable, but
  games need some relay to happen.
- **A mainnet launch.** Mainnet parameters and the genesis hash exist and are
  pinned in `config.py`, but nothing has been deployed on mainnet. Mainnet has no
  premine and no genesis allocation, so there is no custodian to hand off and no
  grant hash to replace; the go/no-go list (testnet soak, bridge audit, published
  benchmarks) lives in `IMPLEMENTATION_PLAN.md`.
- **A trustless Ethereum light client.** The bridge observes the Ethereum leg
  through an operator-configured JSON-RPC endpoint and relies on the HTLC
  timelock and preimage rather than on verifying Ethereum headers.


