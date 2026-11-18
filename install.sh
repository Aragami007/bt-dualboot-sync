#!/usr/bin/env bash
# Installs (or upgrades) bt-dualboot-sync and runs initialization. Usage: sudo ./install.sh
set -euo pipefail

ROOT_DIR="${DESTDIR:-}"
PREFIX="${PREFIX:-/usr/local}"
SBINDIR="${BT_SYNC_SBINDIR:-${ROOT_DIR}${PREFIX}/sbin}"
LIBDIR="${BT_SYNC_LIBDIR:-${ROOT_DIR}${PREFIX}/lib/bt-dualboot-sync}"
SYSTEMD_DIR="${BT_SYNC_SYSTEMD_DIR:-${ROOT_DIR}/etc/systemd/system}"
STATE_DIR="${BT_SYNC_STATE_DIR:-${ROOT_DIR}/var/lib/bt-dualboot-sync}"
SYSTEMCTL="${BT_SYNC_SYSTEMCTL:-systemctl}"

[ "$(id -u)" -eq 0 ] || [ -n "$ROOT_DIR" ] || { echo "Run with sudo: sudo $0"; exit 1; }
cd "$(dirname "$0")"

if [ -z "$ROOT_DIR" ]; then
    echo "==> Dependencies (chntpw = Windows registry tools, ntfs-3g)"
    apt-get install -y chntpw ntfs-3g >/dev/null
fi

echo "==> Installing tool, library, and boot/shutdown/trigger services"
install -d -m 0755 "$SBINDIR" "$LIBDIR" "$SYSTEMD_DIR"
install -m 0755 bt-dualboot-sync "$SBINDIR/bt-dualboot-sync"
install -m 0644 win_patch.py "$LIBDIR/win_patch.py"
install -m 0644 bt-dualboot-sync.service "$SYSTEMD_DIR/bt-dualboot-sync.service"
install -m 0644 bt-dualboot-sync-trigger.service "$SYSTEMD_DIR/bt-dualboot-sync-trigger.service"

if [ -e "$STATE_DIR/uninstall-skip-stop" ] || [ -L "$STATE_DIR/uninstall-skip-stop" ]; then
    rm -f "$STATE_DIR/uninstall-skip-stop"
fi

CLI_CMD="${BT_SYNC_CLI:-$SBINDIR/bt-dualboot-sync}"
if [ -z "$ROOT_DIR" ] || [ -n "${BT_SYNC_CLI:-}" ]; then
    "$CLI_CMD" --install-init || true
fi

if [ -z "$ROOT_DIR" ] || [ -n "${BT_SYNC_SYSTEMCTL:-}" ]; then
    "$SYSTEMCTL" daemon-reload
    "$SYSTEMCTL" enable bt-dualboot-sync.service bt-dualboot-sync-trigger.service
    "$SYSTEMCTL" restart bt-dualboot-sync.service   # activates the shutdown hook for this session
    "$SYSTEMCTL" restart bt-dualboot-sync-trigger.service
fi

echo
if [ -z "$ROOT_DIR" ] || [ -n "${BT_SYNC_CLI:-}" ]; then
    "$CLI_CMD" --status || true
fi
echo
echo "Done. Pair in either Windows or Ubuntu — the other OS is updated automatically"
echo "at the next Ubuntu boot or shutdown.   Status: sudo bt-dualboot-sync --status"
