#!/usr/bin/env bash
# Install the guest network watchdog on the deployment VM.
#
#   sudo deploy/host/install-network-watchdog.sh
#   sudo deploy/host/install-network-watchdog.sh --uninstall
#
# Idempotent: the deploy workflow runs it on every merge so the units survive a
# VM rebuild, and running it twice changes nothing. It touches only
# /usr/local/sbin/sccp-network-watchdog and the two sccp-network-watchdog units
# in /etc/systemd/system; network configuration is left alone.
set -euo pipefail

readonly BIN=/usr/local/sbin/sccp-network-watchdog
readonly UNIT_DIR=/etc/systemd/system
readonly SERVICE="$UNIT_DIR/sccp-network-watchdog.service"
readonly TIMER="$UNIT_DIR/sccp-network-watchdog.timer"
SOURCE_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
readonly SOURCE_DIR

usage() {
    cat <<'EOF'
usage: install-network-watchdog.sh [--uninstall]

Installs deploy/host/network-watchdog.sh as a systemd timer that repairs a guest
NIC whose DHCP client has stopped retrying. Must run as root.
EOF
}

if [[ ${1:-} == -h || ${1:-} == --help ]]; then
    usage
    exit 0
fi

if [[ ${EUID} -ne 0 ]]; then
    echo "install-network-watchdog.sh: run as root (sudo $0)" >&2
    exit 1
fi

if [[ ${1:-} == --uninstall ]]; then
    systemctl disable --now sccp-network-watchdog.timer 2>/dev/null || true
    rm -f "$SERVICE" "$TIMER" "$BIN"
    systemctl daemon-reload
    echo "removed the sccp-network-watchdog timer and its script"
    exit 0
fi

if [[ $# -gt 0 ]]; then
    usage >&2
    exit 2
fi

if [[ ! -d /run/systemd/system ]]; then
    echo "install-network-watchdog.sh: systemd is not running here" >&2
    exit 1
fi

for file in network-watchdog.sh sccp-network-watchdog.service sccp-network-watchdog.timer; do
    if [[ ! -f "$SOURCE_DIR/$file" ]]; then
        echo "install-network-watchdog.sh: missing $SOURCE_DIR/$file" >&2
        exit 1
    fi
done

install -m 0755 "$SOURCE_DIR/network-watchdog.sh" "$BIN"
install -m 0644 "$SOURCE_DIR/sccp-network-watchdog.service" "$SERVICE"
install -m 0644 "$SOURCE_DIR/sccp-network-watchdog.timer" "$TIMER"

systemctl daemon-reload
systemctl enable sccp-network-watchdog.timer
# Restart rather than `enable --now`: on a host where the timer is already
# running, enable is a no-op and the unit keeps the elapse it was armed with, so
# a changed schedule would not take effect until the next reboot. Restarting also
# makes the NextElapseUSecRealtime printed below the one just installed.
systemctl restart sccp-network-watchdog.timer

# Run once now: an install that leaves a broken probe in place should say so at
# deploy time, not on the next outage. A failure here is reported but does not
# fail the deploy -- the timer keeps trying either way.
if ! systemctl start sccp-network-watchdog.service; then
    echo "warning: the first watchdog run failed; see journalctl -t sccp-network-watchdog" >&2
fi

systemctl --no-pager --lines=0 status sccp-network-watchdog.timer
echo "installed $BIN; next run: $(systemctl show -p NextElapseUSecRealtime --value sccp-network-watchdog.timer)"
