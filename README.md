# pve-restore-test

Proves that your Proxmox VE backups can actually be restored, without putting the originals at risk.

Once a week it takes the newest vzdump backup of one VM and

1. restores it as a disposable copy with a reserved ID, network unplugged and passthrough devices removed,
2. checks the partitions, filesystems, important files and SQLite databases on its disks, without writing to them,
3. boots the copy if the host has enough free memory, and runs your own check script inside it,
4. removes the copy and verifies that nothing else on the host has changed.

The next run takes the next VM. It is one Python file without dependencies, made for home labs and small offices that
back up to a NAS or a local disk and do not run a Proxmox Backup Server.

> **Status: early.** This is a cleaned-up, configurable version of a script that runs on one private Proxmox host. The
> public version has been tested end to end on a throwaway installation of Proxmox VE 9.3 ([how](tests/e2e)): restore,
> disk checks, boot, removal, and being stopped or killed halfway. It has **not yet seen many real hosts**, and Proxmox
> VE 8 is untested. Start with `--dry-run`, watch the first real run, and please report what you see.

## Why

A backup job that reports "OK" only says that a file was written. Whether the VM comes back from it is something most
people find out on the worst possible day. Doing a test restore by hand is tedious, and it is risky: a restored VM with
the same IP address, a passed-through disk or autostart can damage the original.

Some things this tool does that I missed elsewhere:

- **A useful test on a small host.** If there is not enough memory to boot the copy, filesystems and files are still
  checked. The result then says `limited` instead of `full`.
- **It understands backups of running VMs.** Unless the guest agent freezes the filesystems, such a backup has
  an open journal, and a plain `e2fsck -n` reports errors even if everything is fine. Here the journal is replayed in a
  temporary overlay (dm-snapshot). Only what remains after that counts as damage.
- **It would rather leave something behind than delete the wrong thing.** See [Safety](#safety).

If you use Proxmox Backup Server, look at [PVE Backup Proofing](https://github.com/Breadth-Security/PVE-Backup-Proofing)
or the [Automated DR Test Engine](https://github.com/itpl-pl/Proxmox-VE-Automated-DR-Test-Engine) instead.

## Requirements and limits

- Proxmox VE 8 or newer (Python 3.11), run as root on the host itself
- VMs backed up with vzdump to a file-based storage (`.vma`, `.vma.zst`, `.vma.gz`, `.vma.lzo`)
- An LVM-thin storage with enough free space for the complete disks of the VM
- QEMU guest agent inside the VM, for the boot test

Not supported yet: containers (LXC), Proxmox Backup Server, copies on ZFS, Ceph or directory storages, VMs with a
cloud-init drive, encrypted guests. Only ext2/3/4 is checked on the disks, directly on a partition or in an ordinary LVM
volume. Other filesystems (XFS, Btrfs, ZFS, NTFS) are not looked at, but the VM can still be booted.

In a cluster it looks at all nodes: a locked guest anywhere postpones the run, and a guest that is changed or migrated
during a run raises an alarm.

The host's kernel mounts the filesystems of the copy (read-only). Use this only for guests you trust.

## Installation

```sh
git clone https://github.com/Orashio14/pve-restore-test
cd pve-restore-test
./install.sh
```

This enables nothing. Next:

```sh
nano /etc/pve-restore-test/config.toml      # storages and VMs, every setting is explained there
pve-restore-test --dry-run                  # only reads, shows what a run would do
```

Then do the first real run and watch it:

```sh
touch /etc/pve-restore-test/enabled         # without this file no real run ever happens
systemctl start --no-block pve-restore-test
journalctl -fu pve-restore-test
```

If you are happy with it, switch on the weekly run. Pick a time that does not collide with your backup jobs:

```sh
systemctl edit pve-restore-test.timer       # optional, the default is Saturday 10:00
systemctl enable --now pve-restore-test.timer
```

To replace the default time, the first `OnCalendar=` has to be empty, otherwise the test runs at both times:

```ini
[Timer]
OnCalendar=
OnCalendar=Sun *-*-* 14:00:00
```

To test a certain VM: `systemctl start --no-block pve-restore-test@101`.

`systemctl stop` aborts a run at any time and removes the copy; this counts as `skipped`. Always start real runs through
systemd: it also removes the copy if the program itself is killed (except in the middle of a restore, see
[Safety](#safety)).

## Results

`pve-restore-test --status` lists all VMs and exits with 1 if a test failed or is overdue, which makes it easy to use
from any monitoring. The files behind it are in `/var/lib/pve-restore-test`:

| File | Content |
|---|---|
| `last.json`, `runs/` | details of the last run and of all runs |
| `last_ok` | time of the last successful run (Unix time) |
| `last_error` | exists as long as there is a problem, one per line |
| `last_warning` | exists as long as there is something to look at |

| Result | Meaning |
|---|---|
| `ok`, scope `full` | disks are fine, the copy booted and your check script was satisfied |
| `ok`, scope `limited` | what could be checked is fine, `reason` says what was left out |
| `skipped` | bad moment (backup running, reboot due, no space, time up); nothing is left behind |
| `failed` | the backup has a problem, or the copy could not be removed; the service fails as well |

A skipped run changes neither `last_ok` nor an existing `last_error`. If every run is skipped, only `--status` (or the age
of `last_ok`) tells you that tests are overdue.

## Checking what is inside

Without a script, a booted copy counts as fine when its guest agent answers. You will want more than that: a script that
prints lines such as `containers_running=5` or `count_documents=1234`. With `compare_with_live = true` the script is also
run in the live VM and the numbers are compared. [examples/docker.sh](examples/docker.sh) explains the format and
checks a Docker host. Only names and numbers are kept, never any other output.

## Safety

The program runs as root and creates and deletes VMs, so these rules matter more than any feature:

- **Backups are only read.** No code path writes to, renames or deletes a backup.
- **One gate for all changes.** Every `qm` command that modifies something goes through a single function. It only accepts
  IDs from the reserved range and refuses options such as `--force`, `--purge` and `--skiplock`.
- **The copy is identified by a random marker**, written by the restore itself. Except for creating it, nothing is done to
  a VM without the right marker, tag and name.
- **Removal is stricter still.** Every disk must belong to the copy, and no other VM may use it. Snapshots, a lock or the
  protection flag prevent removal. In case of doubt the copy stays, and you get a message.
- **The copy cannot reach anything.** Network links are down, and everything that is not on a short list of harmless
  settings is removed: PCI, USB and serial devices, hook scripts, raw QEMU arguments, start order.
- **The host comes first.** The copy is stopped at once if the host runs low on memory or starts swapping. The restore is
  aborted if the thin pool gets too full.
- **Before/after comparison.** Configurations and status of all other guests, logical volumes and backup files are
  recorded before the test and compared afterwards. This also raises an alarm if *you* change something during a run.

If the program is killed or the power fails in the middle of a restore, the half-finished copy has no marker yet. It is
then reported, not deleted. Look at it (`qm config 9940`), remove it yourself, and delete `/var/lib/pve-restore-test/copy.json`.

What a restore test cannot tell you: whether data outside the VM backup is safe (network shares, passed-through disks,
disks with `backup=0`). `--dry-run` lists disks that are not part of a backup.

## Tests

```sh
python3 tests/test_restore_test.py          # simulated Proxmox host, needs neither root nor Proxmox, about 3 minutes
sudo python3 tests/real_devices.py          # real loop devices, LVM and device mapper, needs lvm2
python3 tests/mutation_check.py             # switches off one safety rule at a time: do the tests notice? (long)
tests/e2e/run.sh <empty folder>             # installs a real Proxmox VE in a throwaway VM and tests a backup there
```

## Uninstall

```sh
systemctl disable --now pve-restore-test.timer
pve-restore-test --cleanup
ls /var/lib/pve-restore-test/copy.json
```

Only go on if `copy.json` does not exist. Otherwise there is still a copy that this file describes.

```sh
rm -r /etc/pve-restore-test /var/lib/pve-restore-test /usr/local/share/doc/pve-restore-test
rm /usr/local/sbin/pve-restore-test
rm -r /etc/systemd/system/pve-restore-test*
systemctl daemon-reload
```

## About

Written with the help of [Claude Code](https://claude.com/claude-code). Bug reports are welcome, especially from first
runs. This project is not affiliated with Proxmox Server Solutions GmbH; Proxmox is their registered trademark.

[MIT License](LICENSE)
