# Explore the chain

`src/web` is the browser client: a block explorer, an in-tab wallet, a DEX and a
bridge. It is React Native for Web rendered through Material Design, built with
Vite, and it talks only to the node's `/v1` JSON API — every number on the page
is a field the node sent.

For the day-to-day commands — `npm ci`, `npm run dev` against a node, port and
proxy variables, troubleshooting — see [`src/web/README.md`](../../src/web/README.md).
This page is the tour.

## Build it

```bash
cd src/web
npm ci
npm run build          # tsc --noEmit && vite build -> src/web/dist
```

`sccp node run --web` mounts `src/web/dist` at `/` next to the API, so one process
serves the explorer and the chain it describes:

```bash
sccp --network testnet --data-dir data node run --web
# open http://127.0.0.1:8645/
```

`SCCP_WEB_DIST` points the node at a different build directory. It is an
override, not a hint: a directory without an `index.html` means "no explorer"
rather than a stale bundle from somewhere else.

## Develop against a node

```bash
cd src/web
SCCP_NODE=http://127.0.0.1:8645 npm run dev   # http://localhost:5173
```

The dev server proxies `/v1` to `SCCP_NODE` (default `http://127.0.0.1:8645`).
`VITE_SCCP_API` sets the API base in a build and is baked in at build time:

```bash
VITE_SCCP_API="" npm run build
```

An empty API base is what a hosted build uses, because the node sends no CORS
headers: `/v1` has to be a path on the origin that served the page, which means a
reverse proxy in front of the same host. The deploy that does exactly this is
[`EXPLORER_DEPLOYMENT.md`](../setup/EXPLORER_DEPLOYMENT.md).

## What the pages show

- **Overview** — height, tip age, epoch, peer count, pool sizes, the native ZQWX
  burned by slashing, and the newest blocks and games.
- **Blocks** — newest first, paged with the node's `before_height` cursor rather
  than an offset, so a reorg cannot make a page skip a block. The search box
  accepts a height, a block hash, a transaction id or a bech32 account address.
  A hash and a txid have the same shape, so it asks the node for a block first
  and falls back to the transaction index. An address is checked locally (its
  bech32 checksum and network prefix) and opens `#/accounts/<address>` without
  the block and transaction round trips.
- **A transaction** — the node's index entry for one txid: pending in the
  mempool or mined at a height, its type and block link, and the sender, nonce,
  fee and payload when the node still holds that block's body.
- **A block** — every header field (parent, epoch, beacon, miner, difficulty,
  seal nonce, chain work, merkle/state/roster roots), the coinbase, transactions
  with their payloads, and one card per win proof: game hash, opening and PGN.
- **Games** — proofs in the node's own order: pending first, then newest
  settlement, paged by settle height with the game hash as the tie-break so a
  block carrying several proofs yields exact pages. The header counts every
  game the node knows and the pending subset, not just the current page. A row
  says whether the proof is in a block or still in the mempool and how the chain
  currently judges it.
  A match the relay is still running has no proof yet, so it is not listed: the
  explorer shows a game from the moment a seat's transcript reaches the mempool.
- **A game** — settlement state, the match certificate (both seats, opening,
  engines, start signatures) and the PGN, when this node has cached the
  transcript.
- **Ratings** — the derived Glicko-2 leaderboard: the top ten miners with their
  rating deviation and record, and the distribution of current ratings across
  every rated miner in fixed 100-point bands.
- **A miner** — its current rating, the rank and record behind it, and a line
  chart of one point per epoch. Each point carries its rating and deviation as a
  hover tooltip; the chart is an SVG the page draws from the node's replay, with
  no charting dependency and no server-side history.
- **A token** — its chain record (ticker, ticket, token id, variant, issuance,
  cap and clock), an explorer-maintained off-chain description, the largest
  holders, the transactions that created or moved it, and the miners whose
  blocks carried its proofs. The overview token list, game pages and miner pages
  link here. A token the node has not approved still has this page; its
  description is a generic warning that the explorer has not preapproved it and
  that its creator-supplied name and ticker are not endorsed.
- **An account** — spendable, immature and bonded balances, the next nonce, miner
  registration and the games this node lists with that seat.
- **Wallet** — create or restore a hybrid post-quantum key in the tab, receive
  test coins, send transfers and track pending transactions. The decrypted key
  stays in the page's memory; only the encrypted keyfile is stored in the
  browser, and the passphrase never leaves the tab.
- **DEX** — swap, provide liquidity and create pools in the native AMM.
- **Bridge** — move value between Sepolia and the testnet through an HTLC.

## Supported routes

The page has no network switch: every address it derives, epoch it counts and
payload it signs comes from the node at its API origin (`/v1/status` and
`/v1/params`), and the header prints that id. Change the chain by changing the
node.

The supported views are the explorer, the wallet, the DEX and the bridge. The
legacy Play route (`#/play`, and the old `#/wallet/play` alias) is hidden and
unsupported: it resolves for old bookmarks but is not linked from the menu or the
landing page, and it is not part of the feature set. Use `sccp miner run` for the
protocol-side game flow; the web app is the reader for the resulting matches,
proofs, accounts and tokens.

## Limits

- The site is read-only except for the wallet, DEX and bridge views, which sign
  in the tab. A reload forgets an unlocked key; only the encrypted keyfile
  remains in the browser's storage, and the passphrase and decrypted key never
  leave the tab.
- Routes live in the hash (`#/blocks/12`), so the bundle works from any static
  path without a server-side rewrite.
- A tab left open across a network switch keeps showing the documents it fetched;
  the header's network and tip are the ones to trust.
