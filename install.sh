#!/usr/bin/env bash
# Installs (or upgrades) bt-dualboot-sync and runs it once. Usage: sudo ./install.sh
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "Run with sudo: sudo $0"; exit 1; }
cd "$(dirname "$0")"

echo "==> Dependencies (chntpw = Windows registry tools, ntfs-3g)"
apt-get install -y chntpw ntfs-3g >/dev/null

echo "==> Installing tool and boot/shutdown service"
install -m 0755 bt-dualboot-sync /usr/local/sbin/bt-dualboot-sync
install -m 0644 bt-dualboot-sync.service /etc/systemd/system/bt-dualboot-sync.service
systemctl daemon-reload
systemctl enable bt-dualboot-sync.service
systemctl restart bt-dualboot-sync.service   # activates the shutdown hook for this session

echo
/usr/local/sbin/bt-dualboot-sync --status || true
echo
echo "Done. Pair in either Windows or Ubuntu — the other OS is updated automatically"
echo "at the next Ubuntu boot or shutdown.   Status: sudo bt-dualboot-sync --status"
