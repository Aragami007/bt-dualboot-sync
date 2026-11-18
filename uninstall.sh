#!/usr/bin/env bash
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "Run with sudo: sudo $0"; exit 1; }
systemctl disable bt-dualboot-sync.service 2>/dev/null || true
rm -f /etc/systemd/system/bt-dualboot-sync.service /usr/local/sbin/bt-dualboot-sync
systemctl daemon-reload
echo "Removed. Backups of changed pairing files remain in /var/lib/bluetooth/.btsync-backups/"
