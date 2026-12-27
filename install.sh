#!/bin/sh
# Installs or updates pve-restore-test on a Proxmox VE host. Enables nothing and never overwrites your configuration.
set -eu
cd "$(dirname "$0")"
[ "$(id -u)" = 0 ] || { echo "Please run as root." >&2; exit 1; }
command -v qm >/dev/null || { echo "This is not a Proxmox VE host (qm not found)." >&2; exit 1; }
python3 -c 'import tomllib' 2>/dev/null || { echo "Python 3.11 or newer is required (Proxmox VE 8 or newer)." >&2; exit 1; }

install -d -m 755 /usr/local/share/doc/pve-restore-test
install -d -m 700 /etc/pve-restore-test /etc/pve-restore-test/checks
install -m 755 pve_restore_test.py /usr/local/sbin/pve-restore-test
install -m 644 README.md LICENSE examples/config.toml examples/docker.sh /usr/local/share/doc/pve-restore-test/
install -m 644 systemd/pve-restore-test.service systemd/pve-restore-test@.service \
  systemd/pve-restore-test.timer /etc/systemd/system/
[ -e /etc/pve-restore-test/config.toml ] || install -m 600 examples/config.toml /etc/pve-restore-test/config.toml
[ -e /etc/pve-restore-test/checks/docker.sh ] || install -m 600 examples/docker.sh /etc/pve-restore-test/checks/docker.sh
systemctl daemon-reload

echo "Installed. Next: edit /etc/pve-restore-test/config.toml, then run: pve-restore-test --dry-run"
