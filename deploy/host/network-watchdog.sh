#!/usr/bin/env bash
# Recover the guest NIC when systemd-networkd's DHCP client has given up.
#
# The primary VM is a Debian 12 GCE image: netplan renders
# /run/systemd/network/10-netplan-all-en.network for `en*` with DHCP=yes and
# systemd-networkd is the DHCP client. On 2026-11-24 and again on 2026-12-21 it
# logged
#
#   ens4: Could not set DHCPv4 address: Connection timed out
#   ens4: Failed
#
# and then stopped retrying. `Failed` is terminal for networkd: nothing on the
# host clears it on its own, and only one of the repairs below actually can --
# `link_reconfigure_impl()` returns early unless the link is initialized,
# configuring, configured or unmanaged, `link_carrier_lost_impl()` and
# `link_getlink_handler_internal()` return early on `LINK_STATE_FAILED`, so
# neither `networkctl reconfigure` nor a link flap does anything to a link that
# has logged `Failed`. A daemon restart rebuilds the link from scratch. The stale
# address survived for a while and then went away, and the instance sat RUNNING
# with a dead NIC -- SSH, 80, 443 and 8645 all timed out while systemd, Docker and
# every container were healthy. A reset was the only way back in.
#
# This runs from a timer, once a minute, and does nothing while the metadata
# server answers. When it does not, it walks the whole ladder and stops at the
# first rung the probe confirms:
#
#   1. `networkctl reconfigure`      re-read the .network file, restart the client
#   2. link down/up                  what a physical re-plug would do
#   3. `systemctl restart systemd-networkd`
#
# All three in one run, because a single tick has to be able to finish the job on
# its own: escalating one rung per tick made recovery depend on the timer firing
# again, and on 2026-12-21 it did not. The service had run 8,239 times at a 65 s
# cadence, the last one starting at 00:45:35.36 and finishing at 00:45:35.61, and
# then no tick came in the 2,310 s of monotonic time the guest lived through
# afterwards -- journald was still writing networkd's two `ens4` lines in that
# window. A relative elapse is state systemd re-derives from the triggered unit's
# completion, so the next tick existed only as long as that bookkeeping was kept,
# and when it stopped nothing was left to fire and nothing was logged. The timer
# now keeps time from the calendar (see sccp-network-watchdog.timer). A run that
# walks every rung takes about a minute: the rungs are cheap, the waiting for
# DHCP is not.
#
# Every action is logged to the journal under the `sccp-network-watchdog` tag, so
# `journalctl -t sccp-network-watchdog` is the record of what happened and when.
#
# It never reboots the host and never edits the network configuration; the worst
# case is one of the three repairs above, each of which is what an operator would
# type by hand.
#
# Environment (all optional, used by tests):
#   SCCP_WATCHDOG_IFACE      interface to repair; default: the default route's,
#                           else the first `en*`
#   SCCP_WATCHDOG_PROBE_URL  URL that must answer; default: GCE metadata
#   SCCP_WATCHDOG_STATE_DIR  failure counter; default: /run/sccp-network-watchdog
#   SCCP_WATCHDOG_TIMEOUT    per-probe timeout in seconds; default: 5
#   SCCP_WATCHDOG_SETTLE     seconds to wait for a rung to take; default: 20
#   SCCP_WATCHDOG_BOOT_GRACE seconds of uptime before a dead link counts as an
#                           outage; default: 90
#   SCCP_WATCHDOG_UPTIME     file holding the uptime; default: /proc/uptime
#   SCCP_WATCHDOG_SYSFS      netdevice directory; default: /sys/class/net
#
# Exit status: 0 when the link answers (before or after a repair), 1 when it is
# still unreachable. A failure shows in `systemctl --failed`.

set -euo pipefail

readonly PROBE_URL="${SCCP_WATCHDOG_PROBE_URL:-http://169.254.169.254/computeMetadata/v1/instance/id}"
readonly STATE_DIR="${SCCP_WATCHDOG_STATE_DIR:-/run/sccp-network-watchdog}"
readonly STATE_FILE="$STATE_DIR/failures"
readonly PROBE_TIMEOUT="${SCCP_WATCHDOG_TIMEOUT:-5}"
readonly SETTLE_SECONDS="${SCCP_WATCHDOG_SETTLE:-20}"
readonly BOOT_GRACE="${SCCP_WATCHDOG_BOOT_GRACE:-90}"
readonly UPTIME_FILE="${SCCP_WATCHDOG_UPTIME:-/proc/uptime}"
readonly SYSFS="${SCCP_WATCHDOG_SYSFS:-/sys/class/net}"

log() {
    printf '%s\n' "$*"
    logger -t sccp-network-watchdog -- "$*" 2>/dev/null || true
}

# The interface to look at. The default route names it while the link works; when
# it does not, the first `en*` device is the GCE NIC (eth0 on older images, ens4
# on this one). An explicit SCCP_WATCHDOG_IFACE always wins.
iface() {
    local dev=""
    if [[ -n "${SCCP_WATCHDOG_IFACE:-}" ]]; then
        printf '%s\n' "$SCCP_WATCHDOG_IFACE"
        return
    fi
    dev=$(ip -4 route show default 2>/dev/null |
        awk '{for (i = 1; i < NF; i++) if ($i == "dev") {print $(i + 1); exit}}')
    if [[ -z "$dev" ]]; then
        for path in "$SYSFS"/en*; do
            [[ -e "$path" ]] || continue
            dev=${path##*/}
            break
        done
    fi
    printf '%s\n' "${dev:-ens4}"
}

# Healthy means: the interface still holds an IPv4 address AND the metadata
# server answers over it. The metadata server is also the DHCP server, needs no
# DNS and is off the instance's own failure domain, so one probe covers address,
# gateway and route without depending on anything this host runs.
healthy() {
    local dev="$1"
    ip -4 -o addr show dev "$dev" 2>/dev/null | grep -q ' inet ' || return 1
    curl -fsS --max-time "$PROBE_TIMEOUT" \
        -H 'Metadata-Flavor: Google' -o /dev/null "$PROBE_URL" 2>/dev/null
}

wait_healthy() {
    local dev="$1" seconds="$2"
    local deadline=$((SECONDS + seconds))
    while ((SECONDS < deadline)); do
        healthy "$dev" && return 0
        sleep 3
    done
    healthy "$dev"
}

# Seconds since boot, or 0 when it cannot be read: an unknown uptime must never
# hold a repair back.
uptime_seconds() {
    local up=""
    if [[ -r "$UPTIME_FILE" ]]; then
        IFS=' ' read -r up _ <"$UPTIME_FILE" || true
    fi
    up=${up%%.*}
    [[ "$up" =~ ^[0-9]+$ ]] || up=0
    printf '%s\n' "$up"
}

rung_1() {
    log "rung 1: networkctl reconfigure $1"
    networkctl reconfigure "$1" || log "networkctl reconfigure failed"
}

rung_2() {
    log "rung 2: link down/up on $1"
    ip link set dev "$1" down || log "could not bring $1 down"
    sleep 2
    ip link set dev "$1" up || log "could not bring $1 up"
}

rung_3() {
    log "rung 3: restarting systemd-networkd"
    systemctl restart systemd-networkd.service ||
        log "could not restart systemd-networkd"
}

main() {
    local dev
    dev=$(iface)

    if [[ ! -e "$SYSFS/$dev" ]]; then
        log "interface $dev does not exist yet; nothing to repair"
        return 0
    fi

    if healthy "$dev"; then
        rm -f "$STATE_FILE"
        return 0
    fi

    # Seconds past boot is not an outage: networkd has not finished its first
    # DHCP exchange yet, and a calendar tick lands wherever the minute boundary
    # falls. Repairing here would restart a client that is mid-request.
    if (( $(uptime_seconds) < BOOT_GRACE )); then
        return 0
    fi

    mkdir -p "$STATE_DIR"
    local failures=0
    if [[ -r "$STATE_FILE" ]]; then
        failures=$(<"$STATE_FILE") || failures=0
    fi
    failures=$((failures + 1))
    printf '%s\n' "$failures" >"$STATE_FILE"
    log "$dev is unreachable (consecutive failure $failures); repairing"

    # Every rung in this one run, in order of how much they disturb, stopping at
    # the first one the probe confirms. Rung 3 is the one that actually clears a
    # link that has logged `Failed`, so the ladder cannot stop short of it.
    local rung
    for rung in 1 2 3; do
        "rung_$rung" "$dev"
        if wait_healthy "$dev" "$SETTLE_SECONDS"; then
            log "$dev recovered on rung $rung (consecutive failure $failures)"
            rm -f "$STATE_FILE"
            return 0
        fi
        log "rung $rung did not bring $dev back"
    done

    log "$dev is still unreachable after every rung; the timer will try again"
    return 1
}

main "$@"
