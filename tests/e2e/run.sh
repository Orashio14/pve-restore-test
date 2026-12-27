#!/bin/bash
# End-to-end test on a real Proxmox VE: boots a throwaway Debian VM with KVM, installs Proxmox VE inside it, creates a
# small guest there, backs it up while it is running, and tests that backup. Made for GitHub Actions (Ubuntu, /dev/kvm).
# Nothing outside the working folder is changed. Usage: tests/e2e/run.sh <empty working folder>
set -euo pipefail
repo=$(cd "$(dirname "$0")/../.." && pwd)
work=$1
image=https://cloud.debian.org/images/cloud/trixie/latest/debian-13-genericcloud-amd64.qcow2
mkdir -p "$work"
cd "$work"

curl -fsSL --retry 3 -o base.qcow2 "$image"
qemu-img create -q -f qcow2 -F qcow2 -b base.qcow2 host.qcow2 30G
qemu-img create -q -f qcow2 thin.qcow2 40G
ssh-keygen -q -t ed25519 -N '' -f key
cat > user-data <<CLOUD
#cloud-config
hostname: pve-test
manage_etc_hosts: false
disable_root: false
users:
  - name: root
    ssh_authorized_keys: ["$(cat key.pub)"]
CLOUD
printf 'instance-id: pve-test\nlocal-hostname: pve-test\n' > meta-data
cloud-localds seed.img user-data meta-data

qemu-system-x86_64 -enable-kvm -cpu host -smp "$(nproc)" -m 5120 -display none -serial file:console.log \
  -drive file=host.qcow2,if=virtio -drive file=thin.qcow2,if=virtio -drive file=seed.img,if=virtio,format=raw \
  -nic user,model=virtio,hostfwd=tcp:127.0.0.1:2222-:22 -pidfile qemu.pid -daemonize
trap 'kill "$(cat qemu.pid)" 2>/dev/null || true' EXIT

options=(-i key -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR -o ConnectTimeout=5)
for _ in $(seq 60); do
  ssh "${options[@]}" -p 2222 root@127.0.0.1 true 2>/dev/null && break
  sleep 3
done
tar -C "$repo" --exclude .git -cz . | ssh "${options[@]}" -p 2222 root@127.0.0.1 'mkdir -p /root/repo && tar -xz -C /root/repo'
ssh "${options[@]}" -p 2222 root@127.0.0.1 'bash /root/repo/tests/e2e/inside.sh' && exit 0
scp "${options[@]}" -P 2222 -r root@127.0.0.1:/root/evidence . || true
exit 1
