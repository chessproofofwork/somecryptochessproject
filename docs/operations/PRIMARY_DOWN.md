# Primary down

| | |
| --- | --- |
| Severity | SEV2 — no blocks, no settlement, no faucet |
| Blast radius | `app.proofofchess.com` and `:8645`, every write, the web origins on the same VM |
| First move | is the VM up, is SSH up, is Docker up, is the container restarting — in that order |

This page is for "nothing answers". If something answers and the numbers are
wrong, it is [`CHAIN_STALLED.md`](CHAIN_STALLED.md); if the API answers but the
container state is odd, start here anyway — the ladder below ends at the same
place.

## How to tell

The failure has a shape. Learn the exit codes; they separate a dead listener from
a dead machine from a dead network path, and that is most of the diagnosis.

```bash
curl -sS -o /dev/null -w '%{http_code}\n' https://app.proofofchess.com/v1/status; echo "exit=$?"
```

| Result | Means |
| --- | --- |
| `curl: (7) Failed to connect` | nothing is listening, or a firewall dropped the SYN |
| `curl: (28) Operation timed out` | a firewall is *dropping* rather than rejecting, or the host is wedged |
| `curl: (35) SSL connect error` / `tlsv1 alert` | the listener exists, TLS is not ready — [`TLS_AND_DNS.md`](TLS_AND_DNS.md) |
| `curl: (52) Empty reply` | something accepted the connection and closed it: Caddy up, nginx or node gone |
| HTTP `502`/`504` | the proxy is up and its upstream is not |

Then the machine itself:

```bash
gcloud compute instances list --project=chessproofofwork \
  --format='table(name,zone,status,networkInterfaces[0].networkIP)'
export VM=<the instance serving proofofchess.com> ZONE=<its zone>
gcloud compute instances describe "$VM" --zone="$ZONE" \
  --format='value(status,lastStartTimestamp,lastStopTimestamp)'
```

`TERMINATED` or `STOPPED` with a recent `lastStopTimestamp` is the easiest case
and the one worth checking first, because the fix is one command and it is
usually someone else's billing or quota problem.

## The ladder

Work top to bottom; each rung has one command and one meaning.

**1. The instance is stopped.** Nobody can SSH, and nothing is listening.

```bash
gcloud compute instances start "$VM" --zone="$ZONE"
```

The reserved address follows the instance, so DNS stays valid and the deploy
workflow keeps working. Miners, relay and witnesses come back with the stack
because every service is `restart: unless-stopped`; the node replays
`chain.sqlite` before it serves, so expect minutes of `502`-ish emptiness, not
seconds. Watch it rather than guessing:

```bash
ssh sccp@proofofchess.com 'cd /opt/sccp-testnet && docker compose logs -f --no-color node' | head -40
```

**2. The instance is running and SSH fails.** This is either the network path or
the host, and they need different people.

```bash
gcloud compute ssh "$VM" --zone="$ZONE" --troubleshoot
```

- `Connection refused` on 22 → `sshd` is dead or the firewall rule for the tag was
  changed. The tag is `sccp-node`; without it no rule applies, which looks exactly
  like a dead firewall rule and is more common:

  ```bash
  gcloud compute instances describe "$VM" --zone="$ZONE" --format='value(tags.items)'
  gcloud compute firewall-rules list --project=chessproofofwork \
    --filter='name~sccp' --format='table(name,direction,sourceRanges,allowed[].map().firewall_rule().list())'
  ```

- `Connection timed out` on 22 → the host is alive but not answering: memory
  pressure, a stuck kernel task, or the boot disk is full. Get in out of band and
  look before restarting:

  ```bash
  gcloud compute connect-to-serial-port "$VM" --zone="$ZONE"
  ```

  A serial console that shows a kernel OOM message or a full-disk panic is the
  answer, and it changes the fix: a plain reboot fills the disk again
  ([`DATA_LOSS.md`](DATA_LOSS.md)).

- `Connection timed out` on 22 **and** on 80/443/8645, with the instance
  `RUNNING` and the serial console showing the guest alive (`systemd`, Docker and
  the containers logging) → the guest is healthy and its *network* is not. The
  console repeats `network is unreachable`, including to `169.254.169.254`, and
  the previous boot's journal has the cause:

  ```bash
  ssh sccp@proofofchess.com 'sudo journalctl -b -1 -u systemd-networkd | tail -20'
  ```

  ```text
  ens4: Could not set DHCPv4 address: Connection timed out
  ens4: Failed
  ```

  `Failed` is terminal for systemd-networkd: it stops retrying until the link is
  reconfigured, flapped or the daemon restarted, and nothing on the host does
  that on its own. The stale address survives for a while and then a live
  migration takes it, which is why the outage starts days after the log line. A
  reset is enough and keeps the boot disk, so `chain.sqlite` survives:

  ```bash
  gcloud compute instances reset "$VM" --zone="$ZONE"
  ```

  SSH and the API come back in a minute or two, but the node replays
  `chain.sqlite` before it binds `8645` — on the current chain that is minutes of
  `unhealthy`/`502`, not seconds. Watch it instead of guessing:

  ```bash
  ssh sccp@proofofchess.com 'cd /opt/sccp-testnet && docker compose logs -f --no-color node'
  curl -fsS https://app.proofofchess.com/v1/status
  ```

  `sccp-network-watchdog` (below) is the fix that makes this bullet unnecessary.

**3. SSH works, Docker does not.** The machine is fine; the container runtime is
not.

```bash
ssh sccp@proofofchess.com 'systemctl is-active docker; docker info --format "{{.ServerVersion}}"; docker ps -q | wc -l'
```

`inactive` → `sudo systemctl start docker`, then the stack comes back on its own.
`docker info` hanging is the disk or the daemon's own log; check `df -h /` and
`journalctl -u docker --no-pager | tail -50`.

**4. Docker works, the stack is not up.** Either nothing is running (a manual
`down`, a reboot before Docker was enabled) or something is crash-looping.

```bash
ssh sccp@proofofchess.com 'cd /opt/sccp-testnet && docker compose ps -a'
```

- Everything `Exited` and none restarting → `docker compose up -d` (never `-v`).
- `node` in `Restarting` with a growing restart count → read its log; the exit
  code tells you the class before the message does:

| Exit | Usually |
| --- | --- |
| `137` | SIGKILL: the host's memory killer, or `docker stop` that timed out. `dmesg -T \| grep -i oom` |
| `1` | the node refused to start: bad flag, missing genesis, `StorageError` on `chain.sqlite` |
| `143` | SIGTERM: a stop that was asked for — usually a deploy |

**5. Everything is up and the API still fails.** The last mile: the port, the
proxy, or a node that is serving something else.

```bash
ssh sccp@proofofchess.com 'ss -ltnp | grep -E "8645|8646|8080|8081|:80|:443"'
curl -fsS https://app.proofofchess.com/v1/status
```

A missing `8645` means the node container is not the process you think it is
(`docker compose ps` says `Up`, but the API can still be mid-replay, in which case
the socket is bound later). A missing `:443` is
[`TLS_AND_DNS.md`](TLS_AND_DNS.md). `502` from Caddy with `8080` listening is
nginx failing to read its release tree — [`DEPLOY_FAILURES.md`](DEPLOY_FAILURES.md).

`502` in about a tenth of a second, with the host reachable and the explorer
answering, is the container layer: nothing is listening on `8645`/`8646`. The
stack's `autoheal` sidecar restarts a node, relay or miner whose healthcheck has
failed, so a wedged process recovers on its own within a couple of minutes — a
miner's healthcheck reads `/tmp/sccp-miner-heartbeat`, which its poll loop touches,
so a seat that stops playing without exiting is restarted too. If it is still
unhealthy after two of those, it is crash-looping on something a restart cannot
fix: read `docker compose logs node` and follow
[`CHAIN_STALLED.md`](CHAIN_STALLED.md) or [`DATA_LOSS.md`](DATA_LOSS.md).

## The watchdog on the host

`sccp-network-watchdog.timer` runs `deploy/host/network-watchdog.sh` once a
minute, on the wall clock. It probes the metadata server — no DNS, off the
instance's failure domain, and the same host that answers DHCP — and does nothing
while that answers. When it does not, one tick walks the whole ladder and stops at
the first rung the probe confirms: `networkctl reconfigure`, then a link down/up,
then a `systemd-networkd` restart, each of which is what an operator would type by
hand. It never reboots the host and never edits the network configuration.

Three things about that are deliberate; the first two are what the 2026-12-21
outage was: the watchdog was installed and ticking — 8,239 runs at a 65 s cadence,
not one gap over 65 s in six days, every one of them exiting 0 — and then it never
ticked again while the NIC died.

- The schedule is `OnCalendar=*-*-* *:*:00`, not `OnUnitActiveSec=60s`. A relative
  elapse is state systemd re-derives from the triggered unit's completion, so the
  next tick exists only as long as that bookkeeping is kept. On 2026-12-21 it
  stopped: the last run began at `00:45:35.36` and finished at `00:45:35.61`, and
  in the 2,310 s of guest monotonic time that followed — journald still writing,
  networkd's two `ens4` lines landing at `+1,180 s` and `+2,310 s` — no tick ran
  and nothing was logged to say the watchdog had stopped. Those two lines are the
  whole of what the journal recorded after it.
- All three rungs run inside one tick. `Failed` is terminal for networkd, and on
  systemd 252 `networkctl reconfigure` and a link flap both return early on a link
  in that state (`link_reconfigure_impl()` accepts only initialized, configuring,
  configured or unmanaged), so the restart is the only rung that clears it — three
  minutes away, and dependent on three ticks existing, when they were one per tick.
- No `Wants=systemd-networkd.service` in the service unit: it would order the tick
  behind networkd's own start job. The first tick after boot also lands wherever
  the minute boundary falls, so the script leaves an unhealthy link alone for its
  first 90 seconds of uptime rather than restart a DHCP client that is mid-request.

```bash
ssh sccp@proofofchess.com 'systemctl list-timers sccp-network-watchdog.timer'
ssh sccp@proofofchess.com 'journalctl -t sccp-network-watchdog -n 20 --no-pager'
```

A silent journal is the healthy state. `ExecMainStatus=1` in
`systemctl status sccp-network-watchdog.service` means the last attempt ran out of
rungs and the link is still down, which is a GCP network problem, not a guest one.

It is installed by `deploy-testnet-miners.yml` on every merge, so a rebuilt VM
gets it back without anyone remembering. To install or remove it by hand:

```bash
scp -r deploy/host sccp@proofofchess.com:/tmp/
ssh sccp@proofofchess.com 'sudo bash /tmp/host/install-network-watchdog.sh'
ssh sccp@proofofchess.com 'sudo bash /tmp/host/install-network-watchdog.sh --uninstall'
```

If the watchdog is missing after an incident and the guest is otherwise healthy,
that is the first thing to put back: it is the difference between a migration that
blips the site for a minute and one that takes it down until someone notices.

## Restarting without losing anything

```bash
ssh sccp@proofofchess.com 'cd /opt/sccp-testnet \
  && docker compose logs --no-color --tail=200 > /tmp/before-restart.log \
  && docker compose up -d --remove-orphans \
  && docker compose ps'
```

`up -d` is safe: it recreates containers that are gone or whose image changed and
leaves the volumes alone. Then prove it, with the same check the deploy workflow
uses:

```bash
ssh sccp@proofofchess.com 'cd /opt/sccp-testnet && docker compose exec -T node \
  python /app/deploy/check_testnet_stack.py --node http://127.0.0.1:8645 --relay http://127.0.0.1:8646'
curl -fsS https://app.proofofchess.com/v1/status | jq '{height, tip_hash}'
```

The smoke test waits for the bootstrap height and the relay's attestation, so
"it exits zero" is a stronger statement than "the container is Up". It does not
wait for a game to finish, so confirm a proof is still landing: check `.proofs`
on the last few rows of `/v1/blocks` (or `mined height ... proof(s)` in the node
log), not just `height`. The drip keeps height moving on heartbeat blocks even
after the roster or witnesses have lapsed, so a rising tip alone is not evidence
that matches run; see [`CHAIN_STALLED.md`](CHAIN_STALLED.md).

## What this page does not fix

- **The disk is full.** Every rung above looks healthy and the node still dies in
  a loop. `df -h /` first, always. Go to [`DATA_LOSS.md`](DATA_LOSS.md).
- **The chain advanced but the data is gone.** A restore or a rebuild:
  [`DATA_LOSS.md`](DATA_LOSS.md).
- **The certificate expired while the host was down.** Restarting Caddy reissues,
  but the rate limit is real: [`TLS_AND_DNS.md`](TLS_AND_DNS.md).
- **A page that loads with the wrong headers.** The probe fails on `GET
  https://app.proofofchess.com/ sends no Content-Security-Policy` while the site
  serves pages normally. Nothing on this page applies: the deploy uploaded
  `nginx.conf` and the running nginx never reloaded it, so the fix is
  `docker compose exec -T explorer nginx -s reload` on the VM —
  [`../setup/EXPLORER_DEPLOYMENT.md`](../setup/EXPLORER_DEPLOYMENT.md#response-headers).

## Prevention, in the order it pays off

1. The external check exists: `.github/workflows/watch-site.yml` runs every
   fifteen minutes, asserts the API answers `testnet` and that `height` advanced
   over a minute, and opens an issue it closes again on recovery. That catches a
   node that stops mining, not a page that will not load. A heartbeat-only chain
   still passes it, so a match stall needs the proof check in
   [`CHAIN_STALLED.md`](CHAIN_STALLED.md). Scheduled workflows stop after 60 days
   without repository activity — check `gh run list -w watch-site` before trusting
   the silence.
2. The host watchdog above, so a NIC that loses DHCP recovers by itself instead
   of waiting for a human. A disk and memory alert on the VM is still missing:
   both failures present as "the API is down" and both are visible an hour early
   in `df -h` and `free -m`. Every container is capped in memory and processes
   (`mem_limit`/`pids_limit` in `docker-compose.yml`) as a backstop, so one
   runaway service is now a restart rather than a guest that stops answering —
   the alert is still what tells you it happened.
3. Leave `restart: unless-stopped` and the reserved IP alone. They are why a
   reboot is boring.
4. Do not add a second process to this VM. It already carries the chain, six
   miners, three witnesses, a relay and two web origins on two vCPUs.

