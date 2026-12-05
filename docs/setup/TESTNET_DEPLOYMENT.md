# Deploying the six-miner testnet

Every merge to `main` runs
[`deploy-testnet-miners.yml`](../../.github/workflows/deploy-testnet-miners.yml):

1. build the stack image and push it to GHCR as
   `ghcr.io/<owner>/<repo>:testnet`;
2. over SSH, copy `docker-compose.yml` to the deployment host and install the
   guest network watchdog ([`deploy/host/`](../../deploy/host/)): a systemd timer
   that re-runs DHCP when systemd-networkd's client has given up, the failure
   that took the VM off the network for four days in November 2026;
3. run `docker compose down -v` (fresh chain), pull the new image and start the
   node, bootstrap, genesis demo check (`seed`), relay, three clock witnesses,
   two extra role miners (a deliberately slow seat and a GNU Chess seat), four
   fixed miners (two standard, two Chess960) and the two traffic generators
   (`drip` and `traffic`, which seats the extra miners);
4. run `deploy/check_testnet_stack.py` inside the node container and fail the
   workflow if the node has not reached the bootstrap height, the relay has no
   match, or the relay has no clock witness key (unsigned receipts cannot settle
   a timeout);
5. request `/v1/status` from the public URL and fail if the node is not serving
   `testnet` through DNS;
6. print the `traffic` and `seed` container logs so the deploy record shows both
   starting up. It is informational: the pool never drains on a chain that also
   runs `drip`, and the generator paces itself in minutes, so gating the deploy
   on either would fail on timing rather than on a broken stack.

The traffic generators add no new port, host, firewall rule or DNS record: they
talk to the node over the Compose network and run beside the miners on the same
VM. Their lifetime is the chain's, which is why they are services in this project
rather than a second workflow like the explorer. `docs/operations/RUNBOOK.md` describes the
loop and why it cannot drain the faucet.

The deploy job is skipped until a host is configured, so the image build is
still useful on a repository without a testnet VM.

## The demo pool and bridge

Testnet genesis already contains the demo DEX and bridge activity, so a fresh
deploy opens with a useful `GET /v1/pools` and `GET /v1/htlcs` without waiting
for a Chess960 proof:

- genesis registers C960 as the ordinary custom token with ticket `0960`, then
  allocates 5 ZQWX and 5 C960 to a published demo liquidity wallet and creates
  the ZQWX/C960 pool from them, with the LP shares held by that wallet;
- genesis also records a completed 1-ZQWX HTLC between two published demo
  wallets, using the published demo preimage, so the Bridge **Activity** tab is
  populated at height 0;
- the `seed` service is now an idempotent check: it detects the existing pool and
  HTLC and reports them instead of creating duplicates. It can still create both
  if an operator removes the genesis records from a custom test network.

The genesis allocations and records are ordinary consensus state: the pool is in
`state_root`, the HTLC has a derived `htlc_id`, and both are served by the
production node. `seed` still signs with published stack keys, which is safe for
testnet and never acceptable on mainnet. The Ethereum leg remains an operator
deployment: deploying `EthHtlc` on Sepolia needs a funded Ethereum deployer key,
which the SCCP node deliberately does not hold. Set `SCCP_ETH_RPC_URL` and
`SCCP_ETH_HTLC_CONTRACT` after that one-time contract deploy.

## Public endpoint

The current deployment is published at:

```text
http://app.proofofchess.com:8645
```

Check it from any host:

```bash
curl -sS http://app.proofofchess.com:8645/v1/status \
  | jq '{network, height, tip_hash, mempool}'
```

The endpoint is plain HTTP and the chain is reset on every deploy. Do not use it
for anything of value. The deploy workflow connects to the apex name over SSH
(`sccp@proofofchess.com`); clients only need the node port.

The browser client is a separate deploy:
[`deploy-explorer.yml`](../../.github/workflows/deploy-explorer.yml) publishes
`src/web/dist` at `https://app.proofofchess.com`, on the same VM, behind Caddy
(TLS) and an nginx proxy that puts `/v1` on the page's own origin. The explorer,
wallet, DEX and bridge are hash routes (`#/`, `#/wallet`, `#/dex`, `#/bridge`)
of that one page; the legacy Play route is hidden and unsupported. The same
workflow publishes the static project overview from `src/landing` at the apex,
`https://proofofchess.com/`. This document covers the chain; both web releases
are in [`EXPLORER_DEPLOYMENT.md`](EXPLORER_DEPLOYMENT.md).

## One-time setup

For the GCP-side checklist (project, API, firewall, VM, Docker and SSH), see
[`GCP_RESOURCE_SETUP.md`](GCP_RESOURCE_SETUP.md).

Create a GitHub Environment named `testnet` and set:

| Kind | Name | Meaning |
| --- | --- | --- |
| variable | `TESTNET_DEPLOY_HOST` | `user@host`, for example `sccp@proofofchess.com` |
| variable | `TESTNET_DEPLOY_DIR` | optional checkout directory; default `/opt/sccp-testnet` |
| variable | `TESTNET_DEPLOY_PORT` | optional SSH port; default `22` |
| variable | `TESTNET_PUBLIC_URL` | optional public node URL; default `http://app.proofofchess.com:8645` |
| variable | `SCCP_ETH_RPC_URL` | optional Sepolia RPC for the node's `GET /v1/bridge` document |
| variable | `SCCP_ETH_HTLC_CONTRACT` | optional deployed `EthHtlc` address on Sepolia |
| variable | `SCCP_ETH_CONFIRMATIONS` | optional testnet confirmation-depth override (default `6`) |
| variable | `SCCP_ETH_SCCP_MARGIN` | optional SCCP timelock margin in blocks (default `24`) |
| secret | `TESTNET_SSH_KEY` | private key for that user (ed25519, no passphrase) |
| secret | `TESTNET_KNOWN_HOSTS` | optional pinned host key; without it the workflow runs `ssh-keyscan` |

The host needs Docker Engine with the Compose plugin and ports 8645/8646
reachable from wherever clients will connect. For the current deployment those
are exposed through `app.proofofchess.com`; port 8645 is the node
API and 8646 is the relay. The workflow authenticates to GHCR with its
job-scoped `GITHUB_TOKEN`; either make the package visible to the VM or keep the
package private and let that token pull it (the job requests `packages: read`).

Neither service terminates TLS. If the node and relay are public, put a reverse
proxy or load balancer in front and firewall 8645/8646 so only that proxy can
reach them. The node API is read-heavy plus transaction/proof submission, and
the faucet is unauthenticated by design; an open port is an open faucet.

The deployment is deliberately destructive: `down -v` deletes the chain and
relay state before every deploy. That is what lets the deterministic bootstrap
start at height 0. Do not point this workflow at a chain whose history matters.

## drand egress

Testnet runs drand (PROTOCOL.md section 6), so the bootstrap and the node both
make outbound HTTPS requests: the bootstrap while it builds the epoch boundaries
in its 19-block window, the node whenever it seals one. The endpoint is
`https://api.drand.sh/<quicknet chain hash>/public/<round>`, which is
`DEFAULT_DRAND_URL`, and the chain hash is part of the URL on purpose --
`api.drand.sh/public/<round>` answers with a different chain's signature, which
the pinned key refuses. If the VM has no egress, point both at a proxy that does
(`SCCP_DRAND_URL` is not a compose variable yet: pass `--drand-url` in the
service command) or accept that the stack stops at its first boundary. A failure
here is visible in the bootstrap log as `cannot fetch drand round ... 425 Too
Early` (the round has not been published yet) or a 404 (the URL is not drand's).

## Match window and registration lifetime

The bootstrap registers the four fixed miners and the three witnesses once, for
`registration_epochs` (20 testnet epochs: five blocks each at a 30-second target,
so roughly 50 minutes). The two role seats are funded by the bootstrap in block 1
(`--seat-count`) and register themselves when the traffic fleet starts them, from
their own keys and nonces, so seating them needs no faucet transaction; they
re-register only when it starts them again. The `keeper` service is what carries
the fixed four and the three witnesses past their lease: it polls each seat's
registration, and when one is within `--lead-epochs` (five, by default) of its
last epoch it signs the renewal -- `update_registration` for a miner,
`register_witness` for a witness, both carrying the bond the seat already holds
rather than locking a second one. Without it a deploy has a finite match window:
after it the bootstrap registrations have lapsed, `/v1/status` reports
`witnesses: 0`, and the relay opens no rounds. The node API and the drip still
run, so height keeps advancing on one-transaction heartbeat blocks, but no game
or proof can settle. Nothing is unrecoverable even then -- the seats are
renewable by hand (`sccp miner renew --extend-epochs N`,
`sccp witness register --key /stack/keys/witness-N.key`) -- but with the keeper
running it no longer comes to that, and `down -v` plus a fresh bootstrap stays
the supported reset rather than the only way back.

## Monthly cost estimate

The stack is six miners (four fixed plus two role seats: a deliberately slow one
and a GNU Chess one), three clock witnesses, one node, one relay, the one-shot
bootstrap and seed jobs, and two traffic generators, all small single-threaded
processes. The existing 2 vCPU / 8 GB VM runs them at 0.5 s polling with 5 000
nodes per move; the witnesses are cheap tens of megabytes each. A 4 vCPU / 8 GB
VM leaves more headroom, and is only worth paying for if 0.1 s miner
responsiveness is a product requirement.

| Line item | Assumption | Monthly estimate |
| --- | --- | ---: |
| Compute | 2 vCPU / 8 GB, always on, about $0.066/hour | $48 |
| Block storage | 20 GB SSD (primary) | $3 |
| Egress | 100 GB (status polling, faucet use, proof traffic) | $1 |
| Snapshots/backups | 20 GB | $2 |
| GHCR image storage | under 1 GB, one retained testnet tag | $0 (free tier) |
| GitHub Actions | build + deploy, roughly 10 minutes per merge | $0 (free tier) |
| **Total** | excluding domain/TLS | **about $54/month** |

That is the mainstream-cloud estimate. A budget VPS with equivalent resources
(Hetzner, OVH, a small provider) is commonly **$10–$20/month**, and a
reserved/committed instance can cut the compute line by 30–40%. The current
deployment uses Cloud DNS `A` records for `proofofchess.com` and
`app.proofofchess.com`; the two Let's Encrypt certificates through Caddy are
free, and no managed TLS or load balancer is included.

What is not included: a public RPC/load balancer, DDoS protection, a managed
database, or long-term log storage. The node uses one SQLite file and the relay a
JSON store, so there is nothing else to run at this scale.

The line items assume the VM runs continuously between deploys; they do not imply
that matches run continuously. During the roughly 50-minute registration window
the four fixed miners commit and reveal availability every epoch, the traffic
generator keeps ordinary wallets and the two role seats active, and the drip
keeps a transfer in the pool. Afterwards the node and transfer traffic remain
alive, advancing height on heartbeat blocks, but no round opens until the next
reset. Each deploy also resets the chain,
so block history never grows past what the storage line assumes. Budget another
2 vCPU per additional pair of miners if you keep the one-core per miner
assumption.
