#!/usr/bin/env bash
# Stops and removes bt-dualboot-sync cleanly. Usage: sudo ./uninstall.sh [--purge]
set -euo pipefail

PURGE=0
for arg in "$@"; do
    case "$arg" in
        --purge) PURGE=1 ;;
        -h|--help)
            echo "Usage: sudo $0 [--purge]"
            echo "  --purge   Also remove /var/lib/bt-dualboot-sync/ state, settings, and backups"
            exit 0
            ;;
        *)
            echo "Unknown option: $arg" >&2
            exit 2
            ;;
    esac
done

ROOT_DIR="${DESTDIR:-}"
PREFIX="${PREFIX:-/usr/local}"
SBINDIR="${BT_SYNC_SBINDIR:-${ROOT_DIR}${PREFIX}/sbin}"
LIBDIR="${BT_SYNC_LIBDIR:-${ROOT_DIR}${PREFIX}/lib/bt-dualboot-sync}"
SYSTEMD_DIR="${BT_SYNC_SYSTEMD_DIR:-${ROOT_DIR}/etc/systemd/system}"
STATE_DIR="${BT_SYNC_STATE_DIR:-${ROOT_DIR}/var/lib/bt-dualboot-sync}"
SYSTEMCTL="${BT_SYNC_SYSTEMCTL:-systemctl}"

[ "$(id -u)" -eq 0 ] || [ -n "$ROOT_DIR" ] || { echo "Run with sudo: sudo $0"; exit 1; }

# Suppress stop-time synchronization BEFORE stopping the unit so ExecStop is a no-op.
if [ ! -L "$STATE_DIR" ]; then
    install -d -m 0700 "$STATE_DIR"
    if [ ! -L "$STATE_DIR/uninstall-skip-stop" ]; then
        ( umask 077 && : > "$STATE_DIR/uninstall-skip-stop" )
    fi
fi

if [ -z "$ROOT_DIR" ] || [ -n "${BT_SYNC_SYSTEMCTL:-}" ]; then
    "$SYSTEMCTL" stop bt-dualboot-sync-trigger.service 2>/dev/null || true
    "$SYSTEMCTL" disable bt-dualboot-sync-trigger.service 2>/dev/null || true
    "$SYSTEMCTL" stop bt-dualboot-sync-retry.timer 2>/dev/null || true
    "$SYSTEMCTL" stop bt-dualboot-sync-retry.service 2>/dev/null || true
    "$SYSTEMCTL" reset-failed bt-dualboot-sync-retry.timer bt-dualboot-sync-retry.service 2>/dev/null || true
    "$SYSTEMCTL" stop bt-dualboot-sync-retry-next.timer 2>/dev/null || true
    "$SYSTEMCTL" stop bt-dualboot-sync-retry-next.service 2>/dev/null || true
    "$SYSTEMCTL" reset-failed bt-dualboot-sync-retry-next.timer bt-dualboot-sync-retry-next.service 2>/dev/null || true
    "$SYSTEMCTL" stop bt-dualboot-sync.service 2>/dev/null || true
    "$SYSTEMCTL" disable bt-dualboot-sync.service 2>/dev/null || true
fi

rm -f "$SYSTEMD_DIR/bt-dualboot-sync-trigger.service"
rm -f "$SYSTEMD_DIR/bt-dualboot-sync.service"
rm -f "$SYSTEMD_DIR/bt-dualboot-sync-retry.timer" "$SYSTEMD_DIR/bt-dualboot-sync-retry.service"
rm -f "$SYSTEMD_DIR/bt-dualboot-sync-retry-next.timer" "$SYSTEMD_DIR/bt-dualboot-sync-retry-next.service"
shopt -s nullglob
for link in "$SYSTEMD_DIR"/*.wants/bt-dualboot-sync-trigger.service "$SYSTEMD_DIR"/*.wants/bt-dualboot-sync.service; do
    rm -f "$link"
done
shopt -u nullglob
rm -f "$SBINDIR/bt-dualboot-sync"
rm -rf "$LIBDIR"

if [ -z "$ROOT_DIR" ] || [ -n "${BT_SYNC_SYSTEMCTL:-}" ]; then
    "$SYSTEMCTL" daemon-reload 2>/dev/null || true
fi

if [ "$PURGE" -eq 1 ]; then
    rm -rf "$STATE_DIR"
    echo "Removed bt-dualboot-sync and purged state and backups from /var/lib/bt-dualboot-sync/"
else
    rm -f "$STATE_DIR/uninstall-skip-stop"
    echo "Removed bt-dualboot-sync. State, settings, and backups remain in /var/lib/bt-dualboot-sync/ (use --purge to remove)."
fi
