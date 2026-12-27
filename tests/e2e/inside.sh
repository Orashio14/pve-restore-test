#!/bin/bash
# Second part of the end-to-end test. ONLY for the throwaway VM created by run.sh: it formats /dev/vdb.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive LC_ALL=C.UTF-8
[ "$(hostname)" = pve-test ] || { echo "This is not the throwaway VM." >&2; exit 1; }
step() { printf '\n=== %s\n' "$*"; }
fail() { echo "FAILED: $*" >&2; exit 1; }

step "Install Proxmox VE"
cloud-init status --wait >/dev/null || true
address=$(hostname -I | cut -d' ' -f1)
printf '127.0.0.1 localhost\n%s pve-test.example.com pve-test\n' "$address" > /etc/hosts
curl -fsSL -o /usr/share/keyrings/proxmox.gpg https://enterprise.proxmox.com/debian/proxmox-archive-keyring-trixie.gpg
echo 'deb [signed-by=/usr/share/keyrings/proxmox.gpg] http://download.proxmox.com/debian/pve trixie pve-no-subscription' \
  > /etc/apt/sources.list.d/pve.list
apt-get -qq update
apt-get -qq install -y --no-install-recommends pve-manager qemu-server lvm2 thin-provisioning-tools > /root/apt.log 2>&1 \
  || { tail -50 /root/apt.log; fail "installation"; }
pveversion

step "Storage and bridge"
vgcreate -q vmdata /dev/vdb
lvcreate -q -L 30G -T vmdata/data
pvesm add lvmthin thin --vgname vmdata --thinpool data --content images
pvesm set local --content backup,iso,images
ip link add vmbr0 type bridge
ip link set vmbr0 up

step "Create the guest and start it"
# Filesystems are not frozen for the backup, so that it contains an open journal
curl -fsSL --retry 3 -o /root/guest.qcow2 https://cloud.debian.org/images/cloud/trixie/latest/debian-13-nocloud-amd64.qcow2
qemu-img convert -O raw /root/guest.qcow2 /root/guest.raw
loop=$(losetup --find --show --partscan /root/guest.raw)
udevadm settle
mount "${loop}p1" /mnt
for d in dev proc sys; do mount --bind /$d /mnt/$d; done
rm -f /mnt/etc/resolv.conf
cp /etc/resolv.conf /mnt/etc/resolv.conf
chroot /mnt apt-get -qq update
chroot /mnt apt-get -qq install -y qemu-guest-agent > /dev/null 2>&1 || fail "guest agent"
mkdir -p /mnt/opt/app/data
echo content > /mnt/opt/app/data/file
python3 -c "
import sqlite3
db = sqlite3.connect('/mnt/opt/app/app.db')
db.execute('create table t(a)')
db.executemany('insert into t values (?)', [(i,) for i in range(1000)])
db.commit()"
# Keeps writing, so that the backup is taken in the middle of it
cat > /mnt/etc/systemd/system/busy.service <<'UNIT'
[Service]
ExecStart=/bin/sh -c 'while :; do for i in 1 2 3 4 5 6 7 8 9; do head -c 300000 /dev/urandom > /opt/app/busy.$i; done; sync; rm -f /opt/app/busy.*; sleep 1; done'
[Install]
WantedBy=multi-user.target
UNIT
chroot /mnt systemctl -q enable busy.service
# The image is made for interactive use: its first boot would wait for a key
systemd-machine-id-setup --root=/mnt > /dev/null
chroot /mnt systemctl -q mask systemd-firstboot.service systemd-networkd-wait-online.service
sed -i 's/GRUB_TIMEOUT=.*/GRUB_TIMEOUT=0/' /mnt/etc/default/grub
chroot /mnt update-grub 2> /dev/null
umount /mnt/dev /mnt/proc /mnt/sys /mnt
losetup -d "$loop"
qm create 101 --name app --memory 768 --cores 1 --agent 1,freeze-fs-on-backup=0 --ostype l26 --scsihw virtio-scsi-pci \
  --net0 virtio,bridge=vmbr0 --onboot 1 --args '-serial file:/root/console101.log'
qm importdisk 101 /root/guest.raw thin > /dev/null
qm set 101 --scsi0 thin:vm-101-disk-0 --boot order=scsi0 > /dev/null
qm create 102 --name bystander --memory 128 --scsi0 thin:1 > /dev/null
rm /root/guest.*
# KVM inside KVM inside KVM does not work everywhere, software emulation always does
boots() {
  qm set 101 "$@" > /dev/null
  qm start 101
  for _ in $(seq 100); do qm agent 101 ping 2>/dev/null && return 0; sleep 3; done
  tail -c 3000 /root/console101.log
  qm stop 101
  return 1
}
SECONDS=0
boots --cpu host || boots --cpu x86-64-v2-AES || boots --cpu max --kvm 0 || fail "the guest does not boot"
echo "The guest needed $SECONDS s: $(grep -E '^(cpu|kvm)' /etc/pve/qemu-server/101.conf | xargs)"

step "Back it up while it is running"
vzdump 101 --storage local --mode snapshot --compress zstd --quiet 1
touch -d '2 hours ago' /var/lib/vz/dump/*.vma.zst
sha256sum /var/lib/vz/dump/* > /root/backups.sha256
cp /etc/pve/qemu-server/101.conf /etc/pve/qemu-server/102.conf /root/
# Its work is done, and the copy (with its low CPU priority) would have to compete with it
qm guest exec 101 -- systemctl stop busy.service > /dev/null

step "Install pve-restore-test"
cd /root/repo
./install.sh
cat > /etc/pve-restore-test/checks/app.sh <<'SCRIPT'
echo "ok_root_writable=$(awk '$2 == "/" { split($4, a, ","); print (a[1] == "rw") ? 1 : 0; exit }' /proc/mounts)"
echo "count_rows=$(python3 -c "import sqlite3; print(sqlite3.connect('/opt/app/app.db').execute('select count(*) from t').fetchone()[0])")"
echo end=1
SCRIPT
cat > /etc/pve-restore-test/config.toml <<'TOML'
backup_storage = "local"
target_storages = ["thin"]
copy_memory_mb = 768
boot_timeout_minutes = 30
[guests.101]
expect = ["file:etc/fstab", "dir:opt/app/data", "sqlite:opt/app/app.db"]
check = "/etc/pve-restore-test/checks/app.sh"
compare_with_live = true
TOML

nothing_left() {
  [ ! -e /etc/pve/qemu-server/9940.conf ] || fail "the copy is still there"
  ! lvs --noheadings -o lv_name | grep -q 9940 || fail "disks of the copy are still there"
  ! losetup --list | grep -q -e 9940 -e overlay || fail "loop devices are still there"
  ! dmsetup ls | grep -q '^restore-test' || fail "the overlay is still there"
  ! mount | grep -q /run/pve-restore-test || fail "something is still mounted"
  [ ! -e /var/lib/pve-restore-test/copy.json ] || fail "the note is still there"
}
originals_untouched() {
  sha256sum --quiet -c /root/backups.sha256 || fail "a backup has changed"
  cmp /root/101.conf /etc/pve/qemu-server/101.conf || fail "the live guest has changed"
  cmp /root/102.conf /etc/pve/qemu-server/102.conf || fail "the other guest has changed"
  qm status 101 | grep -q running || fail "the live guest is not running any more"
}
last() { python3 -c "import json; r = json.load(open('/var/lib/pve-restore-test/last.json')); print($1)"; }

# To see why the copy does not boot: its CPU time and its last screen
mkdir -p /root/evidence
while sleep 20; do
  [ -e /run/qemu-server/9940.pid ] || continue
  for id in 101 9940; do
    echo "$(date +%T) $id: $(ps -o time=,stat= -p "$(cat /run/qemu-server/$id.pid)")"
  done >> /root/evidence/cpu.txt
  echo 'screendump -f png /root/evidence/screen.png' | qm monitor 9940 > /dev/null 2>&1
done &
trap 'kill %1' EXIT

step "Dry run"
pve-restore-test --dry-run
nothing_left

step "Full test"
touch /etc/pve-restore-test/enabled
systemctl start pve-restore-test || { cat /var/lib/pve-restore-test/last.json; fail "the run failed"; }
cat /var/lib/pve-restore-test/last.json
[ "$(last "r['result'], r['scope'], r['boot']['copy']['count_rows'], r['disks']['open_journals']")" = "ok full 1000 1" ] \
  || fail "unexpected result"
nothing_left
originals_untouched
pve-restore-test --status

step "Stopped during the restore"
systemctl start --no-block pve-restore-test
for _ in $(seq 100); do [ -e /etc/pve/qemu-server/9940.conf ] && break; sleep 0.2; done
sleep 4
systemctl stop pve-restore-test
cat /var/lib/pve-restore-test/last.json
nothing_left
originals_untouched

step "Killed while the copy is running"
systemctl start --no-block pve-restore-test
for _ in $(seq 600); do qm status 9940 2>/dev/null | grep -q running && break; sleep 0.5; done
qm status 9940 | grep -q running || fail "the copy was not started"
systemctl kill --kill-whom=main -s KILL pve-restore-test
for _ in $(seq 120); do systemctl is-active -q pve-restore-test || [ "$(systemctl show -p SubState --value pve-restore-test)" = stop-post ] || break; sleep 1; done
for _ in $(seq 120); do [ -e /var/lib/pve-restore-test/copy.json ] || break; sleep 1; done
nothing_left
originals_untouched

step "A missing file is noticed"
sed -i 's|file:etc/fstab|file:etc/does-not-exist|' /etc/pve-restore-test/config.toml
systemctl reset-failed pve-restore-test || true
if systemctl start pve-restore-test; then fail "the missing file was not noticed"; fi
last "r['error']" | grep -q 'file:etc/does-not-exist' || fail "wrong error message"
nothing_left
originals_untouched
if pve-restore-test --status; then fail "--status does not report the error"; fi

step "Everything passed"
