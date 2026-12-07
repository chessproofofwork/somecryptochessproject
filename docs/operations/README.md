# Production operations

This folder is for the days after the deploy worked: the chain is up, it holds
value or someone depends on it, and something is now wrong. If the thing does
not exist yet — a new VM, a first certificate, a workflow that has never run —
that is [`../setup/`](../setup), not here.

Every page below follows the same shape, because the order matters more than the
wording: **how to tell it is this**, **which sub-case it is**, **what to do right
now**, **what to do so it does not happen again**, **how to prove it is fixed**.
A page that says "restart it" without saying how to tell whether the restart
helped is not a runbook.

## What is actually running

| Piece | Where | If it dies |
| --- | --- | --- |
| the chain: node, relay, three clock witnesses, four fixed miners plus two role seats, bootstrap, traffic | one GCP VM, `docker-compose.yml`, project `sccp-testnet`, `/opt/sccp-testnet` | no new blocks, no settlement, no faucet |
| the web origins: nginx on `8080`/`8081` behind Caddy on `80`/`443` | same VM, `deploy/explorer/`, project `sccp-explorer` | the pages 404 or the certificate errors; the API is unaffected |
| the images | `ghcr.io/chessproofofwork/somecryptochessproject:testnet` | nothing today, until the next deploy needs to pull |

The web origins hold no state but a certificate. The primary holds the chain
**and the `stack` volume**: the fixed miner, relay and witness keyfiles and the
passphrase that wraps them. The two traffic-owned role seats keep their keyfiles
inside the `traffic` container's own anonymous `/data` volume at
`/data/synthetic-miners`, separate from the node's `node-data` volume, and are
rebuilt from their published seeds if that volume is lost. A run that wipes
volumes has destroyed the fixed identities, not just data; see
[`DATA_LOSS.md`](DATA_LOSS.md).

## Which page

| Symptom | Page |
| --- | --- |
| the site or the API does not answer at all | [`PRIMARY_DOWN.md`](PRIMARY_DOWN.md) |
| the API answers but no proof settles (height may creep on heartbeat blocks) | [`CHAIN_STALLED.md`](CHAIN_STALLED.md) |
| every miner is offline and the roster must be rebuilt from zero (no premine) | [`REBOOTSTRAP.md`](REBOOTSTRAP.md) |
| a container is gone, a volume is empty, the node refuses to open its database | [`DATA_LOSS.md`](DATA_LOSS.md) |
| certificate expired, TLS handshake fails, `curl` exit 35, ACME errors | [`TLS_AND_DNS.md`](TLS_AND_DNS.md) |
| a deploy went red, or went green and changed nothing | [`DEPLOY_FAILURES.md`](DEPLOY_FAILURES.md) |
| the faucet is empty, a key is missing, a key may have leaked | [`FAUCET_AND_KEYS.md`](FAUCET_AND_KEYS.md) |
| unexpected traffic, an open port, a compromised host or credential | [`SECURITY_INCIDENT.md`](SECURITY_INCIDENT.md) |
| "how do I check the stack", restart, faucet and reorg mechanics | [`RUNBOOK.md`](RUNBOOK.md) |
| a node has no peers, or `--discover` refuses a seed list | [`PEER_DISCOVERY.md`](PEER_DISCOVERY.md) |

If the symptom is not in the table, start at [`RUNBOOK.md`](RUNBOOK.md#health-checks)
and decide from there; the triage order below is the same for all of them.

## Severity

The number decides how much you are allowed to break while fixing it. Say it out
loud when you declare an incident, because it is what tells a second person to
stop and help.

| Severity | Definition | Response |
| --- | --- | --- |
| SEV1 | consensus is wrong: two tips, a chain that cannot continue, value at risk, or a key known to be compromised | all other work stops; one person on the fix, one on evidence and comms; change freeze |
| SEV2 | the primary cannot serve, or the chain cannot settle proofs, but data is intact | fix now, single operator, keep every command in the incident log |
| SEV3 | a single public surface is down or wrong: TLS, the web origins, the faucet | fix within the day; the chain does not wait |
| SEV4 | cosmetic: a stale page, a dashboard | fix when convenient; say so in the log |

A green-looking network is not evidence of SEV4: the first move is always to
establish whether the *chain* is settling proofs, not whether pages render or the
height moves.

## The first five minutes

```bash
curl -fsS https://app.proofofchess.com/v1/status | jq '{height, tip_hash, peers, witnesses, mempool}'
ssh sccp@proofofchess.com 'cd /opt/sccp-testnet && docker compose ps -a'
ssh sccp@proofofchess.com 'df -h / && df -i / && free -m'
ssh sccp@proofofchess.com 'cd /opt/sccp-testnet && docker compose logs --tail=50 --no-color node relay'
```

Three answers split the whole problem space:

1. **Does the API answer?** No → [`PRIMARY_DOWN.md`](PRIMARY_DOWN.md).
2. **Is the stack still able to settle a proof?** A rising `height` is not enough:
   the drip's heartbeat blocks keep it moving with no matches. Check
   `/v1/status`'s `witnesses` and whether recent blocks carry `.proofs`; zero
   witnesses, or no proof for far longer than the usual quiet gap, →
   [`CHAIN_STALLED.md`](CHAIN_STALLED.md).
3. **Is the host healthy?** A full disk makes SQLite fail in ways that read like
   corruption, and a 2 vCPU host under memory pressure kills a miner, which reads
   like a stalled chain. `df -h`, `df -i` and `free -m` decide which it is.

## What you may always do

- restart one service (`docker compose restart node`), or the whole stack
  (`docker compose up -d`) — a restart replays `chain.sqlite` and reconnects
  every seat;
- roll the web release symlink back ([`DEPLOY_FAILURES.md`](DEPLOY_FAILURES.md));
- re-run a failed workflow, once you know which step failed.

## What you may never do during an incident

- `docker compose down -v` on the primary. The `-v` deletes `node-data` **and
  `stack`**: the chain resets to the bootstrap and every key is gone. The deploy
  workflow does this on purpose, on a network whose data is worthless. During an
  incident it turns a SEV2 into a SEV1.
- delete `chain.sqlite` to "clear a lock" or a corrupt-row error, before
  [`DATA_LOSS.md`](DATA_LOSS.md) says it is the last resort, and before there is a
  copy on another disk;
- change consensus parameters (difficulty, `wins_required`, bond, epoch length)
  to make a stall go away;
- rotate the genesis on a network other people have used — the hash is the
  network's identity, and their nodes will refuse it;
- move a key from `stack` to a second host to "share the load". Two nodes signing
  for one seat is equivocation, and on a value-bearing chain it is slashable;
- restart Caddy in a loop while ACME fails. Five duplicate certificates a week
  per name is Let's Encrypt's limit and it does not reset when you do.

## Detection

`.github/workflows/watch-site.yml` probes the public surfaces every fifteen
minutes and asserts the two things a status page cannot: that the API answers,
and that `height` moved (a node that answers but has stopped mining is in
[`CHAIN_STALLED.md`](CHAIN_STALLED.md)). It also asserts that the wallet origin
sends a `Content-Security-Policy` that forbids framing — a header that is missing
because a deploy skipped `nginx.conf`, or uploaded it and never reloaded nginx,
is invisible on the page and obvious there. That second case is not an outage and
is not on the ladder below: it is one `nginx -s reload` on the VM, in
[`../setup/EXPLORER_DEPLOYMENT.md`](../setup/EXPLORER_DEPLOYMENT.md#response-headers).
Because the drip keeps height moving on heartbeat blocks, this probe passes while
the roster or witnesses are expired; watch block `.proofs` (or the node log's
`mined height ... proof(s)` lines) for that case. A failed run opens one "Site
down" issue
and keeps the run red until a later tick sees the site healthy and closes the
issue; GitHub also emails the user who last edited the cron. It is the only
automated pager, and it sees only what the public endpoints expose.

On the VM, `sccp-network-watchdog.timer` runs every minute and repairs a guest NIC
whose DHCP client has stopped retrying (the failure behind the 2026-11-24
outage: four days down with the instance `RUNNING` because nothing on the host
ever re-ran DHCP). `journalctl -t sccp-network-watchdog` is its log; the repair
and its verification are in [`PRIMARY_DOWN.md`](PRIMARY_DOWN.md#the-watchdog-on-the-host).

Inside the stack, `autoheal` restarts the node, the relay or any of the four
fixed miner services when its healthcheck has failed. The two role seats are
children of the `traffic` container, which repairs them itself. A process that is
alive but not serving never exits, so `restart: unless-stopped` alone leaves it
wedged with a dead port
and a `502` from nginx: that was 2026-11-28, with the host and the explorer both
fine and `8645` gone. The node and the relay are judged on their port. A miner has
no port, so `sccp miner run --heartbeat-file` touches a file after every relay poll
and its healthcheck reads that mtime: five silent minutes is a stopped loop, not a
quiet epoch, because the loop ticks whether or not the seat has a game. The
witnesses carry no label — they are read-only observers, and the failure that
actually stops them (a key the relay does not trust) is not one a restart fixes; it
already shows up as refused claims.

Scheduled workflows are disabled after 60 days without repository activity, so an
empty `gh run list -w watch-site` is not proof the site is up. Before mainnet,
add a check that pages a person directly instead of relying on an issue.

## Reading order for a new operator

1. [`INCIDENT_RESPONSE.md`](INCIDENT_RESPONSE.md) — roles, the order of
   operations, and what a postmortem has to contain.
2. [`RUNBOOK.md`](RUNBOOK.md) — how the stack is put together and what healthy
   looks like.
3. The scenario pages, in the order a real outage tends to visit them:
   primary down, chain stalled, data loss.
4. The setup page for the thing you are about to touch, so you know what the
   command was *supposed* to do: [`../setup/`](../setup).

