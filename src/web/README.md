# `src/web` — the ZQWX explorer

The browser client: a block explorer, an in-tab wallet, a DEX and a bridge. React
Native for Web rendered through Material Design (`react-native-paper`), bundled by
Vite, TypeScript in strict mode.

It talks to the node's `/v1` JSON API. Every number on screen is a field the node
sent and every response is typed in [`src/types.ts`](src/types.ts). There is no
fixtures mode: with no node reachable, the pages say so rather than invent data.
The legacy Play route (`#/play`) is hidden and unsupported and is not part of the
advertised feature set.

## Requirements

- **Node.js 20.19+ or 22.12+** — Vite 8's engine range (`node -v`).
- **npm**, using the committed `package-lock.json` (`npm ci`).
- **The `sccp` CLI** for the node the page reads: `pip install -e .` from the
  repository root, or `.venv/bin/sccp`. Not needed if you only point a build at a
  node running somewhere else.

## Quick start: let the node serve the explorer

The shortest path, and the way a testnet runs it: one process serves the bundle at
`/` and the API at `/v1`, so the page and its data share an origin.

```bash
cd src/web
npm ci
npm run build          # tsc --noEmit && vite build -> src/web/dist

cd ../..
sccp --network testnet --data-dir data node run --web
# explorer  http://127.0.0.1:8645/
# API       http://127.0.0.1:8645/v1/status
```

`--web` mounts `src/web/dist`. `SCCP_WEB_DIST=/srv/explorer` mounts a build
somewhere else — it is an override, not a hint: if that directory holds no
`index.html` the node exits with status 2 and tells you to build, instead of
serving some stale bundle it found elsewhere. Add `--host 0.0.0.0` to expose it
beyond loopback.

`--network devnet --data-dir data-devnet` works the same way and starts from an
empty chain (height 0), which is the least surprising thing to click around in.
Each network wants its own data directory: the SQLite file is bound to the network
it was created for.

## Development: Vite with hot reload

Two terminals, node first:

```bash
# 1. a node to read
sccp --network testnet --data-dir data node run           # 127.0.0.1:8645

# 2. the dev server
cd src/web
npm ci
npm run dev                                            # http://localhost:5173
```

A local devnet node is `sccp --network devnet --data-dir data-devnet node run` —
give it its own directory, because a SQLite file is bound to the network it was
created for and a node refuses to open it under another id.

A fresh directory is a genesis-only chain, so the header says `height 0` until
something makes blocks — and nothing mines testnet for you. Either make them
(`--mine`; testnet's target is one block every 30 seconds), or pull the shared
chain once at startup:

```bash
sccp --network testnet --data-dir data node run \
  --peer http://app.proofofchess.com:8645
# synced http://app.proofofchess.com:8645: +121 blocks to height 121
```

The dev server proxies `/v1` to `SCCP_NODE` (default `http://127.0.0.1:8645`), so
the browser only ever talks to `localhost:5173` and nothing needs CORS:

```bash
SCCP_NODE=http://127.0.0.1:9000 npm run dev    # node somewhere else
npm run dev -- --port 5273                     # dev server port busy
```

`npm run preview` serves the built `dist/` on `http://localhost:4173` with the
same `/v1` proxy — the fastest way to check a production build against a local
node.

## Which network is this page on?

The page has no network switch, and it should not: every address it derives,
every epoch it counts and every payload it signs comes from the node at its API
origin — `/v1/status` for the network id, `/v1/params` for the epoch length, the
bond and the clock control. The header prints that id, and the parameters are
re-read whenever it changes, so a tab left open across a restart cannot mix one
chain's height with another chain's epochs.

So "the explorer says devnet" means "the node at `API_BASE` is a devnet node":
either `SCCP_NODE`/`VITE_SCCP_API` points at the wrong process, or the process on
`:8645` is the devnet one from an earlier demo. `curl -s http://127.0.0.1:8645/v1/status`
answers the question without the browser.

The relay is a separate process used by the unsupported legacy Play route. A
normal explorer, wallet, DEX or bridge deployment does not need it and does not
advertise it.

## Against a node on another origin

`VITE_SCCP_API` sets the API base at **build time** (empty means "same origin"):

```bash
VITE_SCCP_API=https://testnet.example.com npm run build
```

Two things to know before doing that:

- The value is compiled into the bundle. Change it by rebuilding, not by editing
  anything at runtime.
- The node sends no CORS headers, so a browser refuses a cross-origin `fetch` from
  a statically hosted build. Publish `dist/` behind the same origin as the API —
  one nginx with `location /` for the files and `location /v1` proxied to the node
  — or keep using the node's own `--web`.
- The relay is not part of the supported app. `VITE_SCCP_RELAY` only affects the
  hidden legacy `#/play` route; no supported view calls it, and no deployment
  needs `sccp matchmaker run` or a `/relay` proxy.

The hosted chain (`http://app.proofofchess.com:8645`) answers `/v1`
and nothing else: `http://…:8645/` is a `{"detail":"Not Found"}`, because that
node was deployed without `dist/` behind `--web`. Point a local dev server at it
instead of expecting a page there:

```bash
SCCP_NODE=http://app.proofofchess.com:8645 npm run dev
```

The published page is the same origin as its API:
`https://app.proofofchess.com`, where nginx serves the bundle and
proxies `/v1` and `/relay`, behind a Caddy terminator that holds the certificate.
That is the shape a hosted build always needs: the
API on the page's own origin, the relay on a path of it. The apex
`https://proofofchess.com/` is a separate static landing page in
[`src/landing`](../landing); it links into the app and has no API proxy. The
deploy, its firewall rules, its DNS records and its rollback are in
[`docs/setup/EXPLORER_DEPLOYMENT.md`](../../docs/setup/EXPLORER_DEPLOYMENT.md).

## Scripts

| Command | What it does |
| --- | --- |
| `npm run dev` | Vite dev server on `:5173`, `/v1` proxied to `SCCP_NODE` |
| `npm run build` | `tsc --noEmit`, then `vite build` into `dist/` |
| `npm run preview` | serves `dist/` on `:4173` with the same proxy |
| `npm run typecheck` | `tsc --noEmit` |
| `npm test` | Vitest over `src/**/*.test.ts`; offline, no node needed |

## Configuration

| Variable | Read by | Default | Meaning |
| --- | --- | --- | --- |
| `SCCP_NODE` | `npm run dev`, `npm run preview` | `http://127.0.0.1:8645` | proxy target for `/v1` |
| `VITE_SCCP_API` | the bundle, at build time | empty (same origin) | absolute API base |
| `VITE_SCCP_RELAY` | the bundle, at build time | `http://127.0.0.1:8646` | relay base for the hidden legacy `#/play` route only; supported views do not use it |
| `SCCP_WEB_DIST` | `sccp node run --web` | `src/web/dist` | directory to mount |

There are no per-view origin variables: Explorer, Wallet, DEX and Bridge are hash
routes on `https://app.proofofchess.com`, served by the same bundle.

## Routes

| Route | Page |
| --- | --- |
| `#/` | overview: height, tip age, epoch, peers, pool sizes, newest blocks and games |
| `#/blocks` | blocks newest first, paged by the node's `before_height` cursor |
| `#/blocks/12`, `#/blocks/<hash>` | one block: header, coinbase, transactions, proofs |
| `#/transactions/<txid>` | one transaction: whether it is pending or mined, its block and body |
| `#/games` | proofs in the node's order: pending first, then newest settlement; the header counts the whole chain, not the page |
| `#/games/<game_hash>` | settlement state, the match certificate, the PGN |
| `#/ratings` | miner Elo: the top ten, their record and deviation, and the distribution |
| `#/miners/<address>` | one miner: current rating, a line chart per epoch, its games |
| `#/tokens/<reference>` | one token: record and off-chain description, issuance, top holders, token transactions, top miners (unapproved tokens get a generic warning) |
| `#/accounts/<address>` | balances, nonce, miner registration, that seat's games |
| `#/wallet/play` | hidden legacy alias for `#/play`; unsupported, kept only so old bookmarks resolve |
| `#/play` | hidden, unsupported legacy play route; not linked from the menu or landing page |
| `#/dex` | swap ZQWX and variant tokens (the DEX's default tab) |
| `#/dex/liquidity` | add/remove liquidity and view LP positions |
| `#/dex/create` | create a new constant-product pool |
| `#/bridge` | buy ZQWX with ETH (the bridge's default tab) |
| `#/bridge/sell` | publish signed sell orders and follow/refund their HTLC legs |
| `#/bridge/activity` | SCCP hash locks involving the connected wallet |
| `#/wallet` | the wallet: unlock or create a keyfile, ZQWX and variant-token balances, nickname, pending transfers |
| `#/wallet/send` | build, review and sign a ZQWX or C960 transfer, with an optional recipient nickname |
| `#/wallet/receive` | the address, every token it can receive, a copy button and its public-key fingerprint |
| `#/wallet/faucet` | ask the testnet faucet for funds, with the request's progress |
| `#/wallet/history` | transactions touching the account, scanned from blocks, plus pending rows |
| `#/wallet/settings` | nickname, keyfile export, auto-lock, forget-this-browser |

Routing lives in the hash, so the bundle works from any static path with no
server-side rewrite rule.

`#/` is the explorer overview, and `#/wallet`, `#/dex` and `#/bridge` are the
other landing views: one origin, one bundle, no hostnames. The hamburger offers
Explorer, Wallet, DEX and Bridge, and switches by hash so the unlocked keypair
(memory-only) stays in the tab. The legacy Play route is hidden and unsupported:
`#/play` and `#/wallet/play` resolve for old links but are not advertised. Each
supported view is a direct, bookmarkable URL (`lib/site.ts` maps the views to
their hashes).

DEX and Bridge are gated by the shared wallet session. The strip under the
header says `Wallet active` with the shortened address and a Lock button, or
`Wallet inactive` with a link to open the wallet. Locking there clears the key for
the whole tab.

Browser storage is per origin, and every view now shares one origin, so the
encrypted keyfile, the unlocked keypair and the wallet settings are available in
the explorer, the DEX and the bridge without an import. The hamburger stays on
that origin, which is what keeps the in-memory key in the tab. Opening
`https://app.proofofchess.com` on another device still needs its own keyfile in that
browser.

The tab icon is [`public/favicon.svg`](public/favicon.svg): four centre squares of
a chessboard (d4, d5, e4, e5) cropped into a circle, in that board's own
`squareLight`/`squareDark` colours. Vite copies `public/` into `dist/` untouched
and `base: "./"` rewrites the `index.html` link to `./favicon.svg`, so the one
build serves the icon from `/` (node `--web`) and from a subdirectory on a static
host.

## The bridge

`#/bridge` is a trustless ETH↔ZQWX atomic swap, not a custodian. A maker signs a
sell-ZQWX order with the wallet's hybrid key and binds an Ethereum address; a
taker locks ETH in `contracts/EthHtlc.sol` under `sha256(secret)`, then the maker
verifies that transaction and locks ZQWX with the same hash under a timelock that
expires before the ETH leg by the network's margin. The taker claims ZQWX
(revealing the secret) and the maker claims ETH with it. Both legs have
independent refunds, so a stalled counterparty costs time, not funds.

The page reads the node's `GET /v1/bridge` document. Its chain id is fixed by the
SCCP network and cannot be overridden:

| SCCP network | Ethereum environment | Chain id |
| --- | --- | --- |
| `devnet` | Anvil | `31337` |
| `testnet` | Sepolia | `11155111` |
| `mainnet` | Ethereum | `1` |

An EIP-1193 wallet (MetaMask) signs the Ethereum leg. The page refuses to sign
when the wallet's `eth_chainId` differs, and a maker refuses to lock ZQWX until
it has verified the ETH transaction's depositor, contract, value, hashlock,
timelock and beneficiary. The node operator sets `SCCP_ETH_RPC_URL` and
`SCCP_ETH_HTLC_CONTRACT`; see [`deploy/README.md`](../../deploy/README.md) and
[`contracts/README.md`](../../contracts/README.md). A taker's preimage is kept in
this origin's `localStorage` (keyed by order id) only until the claim reveals it,
so a reload can resume the swap; it is not a wallet seed and it opens exactly one
hashlock. The order book is deliberately off-consensus and in memory: a node
restart drops open orders, which can be re-posted; a taken swap's SCCP leg is
still in consensus state and remains visible at `#/accounts/<address>`.


## The wallet

`#/wallet` opens the same keyfile the
CLI writes — not a second format. `lib/keystore.ts` is a port of
`sccp/crypto/wallet.py`:

| Concern | Implementation |
| --- | --- |
| KDF | `@noble/hashes` scrypt, parameters read from the file (default `n = 2^17`, `r = 8`, `p = 1`) |
| AEAD | WebCrypto AES-256-GCM, 12-byte nonce, canonical JSON of the header as associated data |
| secret | the 32-byte master seed both key halves derive from |
| backup | 24 BIP-39 words encoding that seed, from the same English list the CLI uses |
| at rest | the encrypted document in IndexedDB; never the seed, never the passphrase |
| in memory | the derived keypair while unlocked; auto-locked after 5 minutes idle (configurable) |

`keystore.test.ts` pins a keyfile generated by `scripts/make_web_vectors.py`:
creating the same wallet here must reproduce the document and ciphertext byte for
byte, unlocking it must yield the same seed, and editing any authenticated header
field must fail instead of decrypting. `mnemonic.test.ts`'s vector is the phrase
the Python module prints for that seed.

What the page does:

- **Create** — passphrase (12 characters minimum, as in the CLI), generate in the
  tab, show the 24 words once, require them to be acknowledged, then store the
  encrypted keyfile.
- **Restore** — 24 words plus a new passphrase, re-encrypted with a fresh salt and
  nonce around the same seed.
- **Open** — pick the keyfile `sccp wallet new` wrote (or paste its JSON) and
  unlock it; the file is read in the tab and never uploaded, the picker offers
  `.key`/`.json`/`.txt`, and the header is validated while the decrypted seed has
  to derive the address it names.
- **Balances** — `GET /v1/accounts/<address>` polled every 8 seconds, with a
  Refresh button and a copy-address button; the nickname from Settings heads the
  page.
- **Play** — the table, signed with the unlocked key: register, commit
  availability, reveal, join a paired match, play, announce the proof. No seed
  field and no throwaway seat: the wallet's account is the seat.
- **Faucet** — its own tab, because funding is a step and not a button on every
  page: `POST /v1/faucet` on testnet and devnet, with a visible in-progress bar
  until the node answers and the grant's txid afterwards. On mainnet the tab says
  the service does not exist rather than hiding a button.
- **Send** — choose native ZQWX or a variant token such as C960, then an amount
  and fee (the fee is always ZQWX), an optional nickname for the recipient (saved
  in this browser, never in the keyfile), a review screen showing every signed
  field plus the txid, then a hybrid signature and `POST /v1/tx`. The next nonce
  is kept locally because the account view reports the *committed* one; an
  accepted transfer is remembered as pending and a notice confirms it.
- **History** — the node has no history endpoint, so the tab scans `/v1/blocks`
  backwards from the tip (200 blocks to start), keeps the transactions that touch
  the address, and caches the window in IndexedDB. It names the heights it covered
  and offers "newer", "older" and "rescan" rather than pretending to be complete.
  Every row carries a copy button for its txid and one for the address it names (the
  pool id on a swap). A swap is one row with both of its legs: the exact `amount_in`,
  the asset the pool paid out (from the pool's immutable pair, which `pool_id`
  hashes) and the `min_amount_out` floor the chain enforced, because a block keeps
  the bound and not the fill. Transfers this browser signed but no block has carried
  yet appear above the scan until the committed nonce passes them, and
  counterparties show their nickname when there is one.
- **Export** — the keyfile, byte-compatible with the CLI's JSON layout, for
  `sccp wallet balance --key` and `wallet import-mnemonic`.

Not here yet: a QR code, and a service worker/manifest for installability. The
auto-lock timer, the review screen and the scan's explicit window are the parts
that matter for safety and they are in.

## The wallet is in the tab

The wallet view holds an encrypted keyfile and, while unlocked, the hybrid keypair
in memory. That one key is the account the Explorer links to, the account the DEX
and Bridge sign with, and the account the CLI can open with `--key`. Locking the
wallet (or its idle timer) clears the keypair for the whole tab. The legacy Play
route used the same key to take a relay seat; that route is hidden and unsupported
and is not part of the wallet's supported workflows.

## Checks

```bash
# in src/web
npm run typecheck
npm test                     # vitest: canonical JSON, bech32, keys, protocol,
                             # transactions, certificates, proofs, the verifier

# in the repository root
python scripts/make_web_vectors.py             # regenerate src/lib/vectors.json
python -m pytest tests/unit/test_web_vectors.py
```

The TypeScript ports in `src/lib` are held to the Python implementation by
generated vectors (`src/lib/vectors.json`), so a change to canonical JSON, the hash
domains, bech32, the match id, the colour draw, the game hash, a transaction
envelope, a certificate payload or a whole win proof fails on whichever side moved
first. `test_web_vectors.py` re-reads the same file against `sccp` itself, so the
document cannot go stale in the other direction either.

CI runs exactly those steps on every push and pull request — the `web` job in
[`.github/workflows/ci.yml`](../../.github/workflows/ci.yml), on Node 22 and 24,
with `npm ci` against the committed lock file — and uploads `dist/` as the
`web-dist` artifact.

## Where things live

```
src/
├── main.tsx           # createRoot + StrictMode
├── App.tsx            # theme and node providers, header, routes, lazy-loaded Play
├── components/        # Chrome (layout, offline banner), block and game tables
├── views/             # Dashboard, Blocks, BlockDetail, Games, GameDetail,
│                      # TokenPage, AccountView, Play, NotFound
├── lib/               # canonical JSON, hashing, bech32, keys, protocol ports,
│                      # transactions (tx), certificates, proofs, verifier,
│                      # relay client, formatters, generated vectors
├── api.ts             # typed /v1 client
├── types.ts           # every response shape
├── router.ts          # hash routing
├── theme.ts           # Material light and dark themes
└── useResource.ts     # fetch with abort, refresh interval, wall clock
```

## When it does not work

- **The header says `height 0`** — the node's data dir holds no blocks yet: a
  fresh `--data-dir` is a genesis-only chain, so there is nothing to show. The
  page is innocent here — it prints `/v1/status` verbatim. Nothing mines testnet
  for you either: make blocks (`--mine`, one every 30 seconds) or sync once from
  the hosted node (`--peer http://app.proofofchess.com:8645`, which
  prints `synced …: +121 blocks to height 121`). A dir that "went back to 0" is a
  different `--data-dir`, not a lost chain — the SQLite file is bound to one path.
- **`no built explorer found`** (exit 2) — `sccp node run --web` found no
  `src/web/dist/index.html`. Run `npm ci && npm run build` in `src/web`, or point
  `SCCP_WEB_DIST` at the build you have.
- **Blank page, 404s for `/assets/*`** — a static host is serving the wrong
  directory; `dist/` must be the document root. The bundle's `base` is `./`, so a
  subdirectory works too.
- **"cannot reach the node at this origin"** — no node behind the page. Start one,
  or fix `SCCP_NODE` (dev and preview) / `VITE_SCCP_API` (a build); the panel's hint
  names the command and the variable.
- **"the faucet is disabled on mainnet"** — expected; a mainnet wallet cannot be
  funded from the page.
- **"cannot reach the relay at http://127.0.0.1:8646"** — this can only come from
  the hidden legacy Play route. The supported views never call the relay; use the
  explorer, wallet, DEX or bridge instead.
- **`EADDRINUSE` on 8645** — something is already listening there; the compose
  stack in `deploy/` publishes 8645. Use `--port 8650`, then either open
  `http://127.0.0.1:8650/` or `SCCP_NODE=http://127.0.0.1:8650 npm run dev`.
- **Vite warns that `optimizeDeps.esbuildOptions` is deprecated** — harmless: Vite 8
  optimizes with Rolldown and still honours the option, which react-native-web's
  untranspiled JSX relies on.
- **A tab left open across a network switch** keeps showing the documents it
  fetched; the header's network id and tip are the ones to trust.

For the explorer's role in the wider system, see
[`docs/guides/EXPLORE_THE_CHAIN.md`](../../docs/guides/EXPLORE_THE_CHAIN.md).
