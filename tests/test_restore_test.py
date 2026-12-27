#!/usr/bin/env python3
"""Tests with a fake Proxmox VE host. They need neither root nor Proxmox. Run: python3 tests/test_restore_test.py"""
import contextlib
import datetime
import importlib.util
import json
import os
import re
import shutil
import signal
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
MODULE = os.environ.get('MODULE_UNDER_TEST', f'{HERE}/../pve_restore_test.py')
G = 2**30
MARKER = 'RT-20260101080000-0123456789abcdef'
OPEN_JOURNAL = {'e2fsck': 4, 'dumpe2fs': 'Filesystem features: has_journal needs_recovery\nFirst orphan inode:       12\n'}
COMMANDS = 'qm pvesm lvs lvchange losetup mount umount dumpe2fs e2fsck dmsetup systemctl'.split()

PLAIN = ('agent: 1\nballoon: 1024\nboot: order=scsi0\nide2: none,media=cdrom\nmemory: 2048\nname: alpha\n'
         'net0: virtio=AA:BB,bridge=vmbr0\nnet1: virtio=AA:BC,bridge=vmbr1\nonboot: 1\n'
         'scsi0: big:vm-301-disk-0,size=32G\n#qmdump#map:scsi0:drive-scsi0:big:raw:\n')
GUESTS = {
    303: 'agent: 1\nbios: ovmf\nefidisk0: big:vm-303-disk-1,size=4M\nmemory: 2048\nname: gamma\nnet0: virtio=AA:BB,bridge=vmbr0\n'
         'onboot: 1\nscsi0: big:vm-303-disk-0,size=32G\nserial0: socket\nstartup: order=1\nusb0: host=1-1\n'
         '#qmdump#map:efidisk0:drive-efidisk0:big:raw:\n#qmdump#map:scsi0:drive-scsi0:big:raw:\n',
    301: PLAIN,
    302: PLAIN.replace('301', '302'),
    304: 'agent: 1\nhostpci0: 0000:01:00,pcie=1\nmemory: 8192\nname: delta\nnet0: virtio=AA:BB,bridge=vmbr0\nonboot: 1\n'
         'scsi0: big:vm-304-disk-0,size=64G\nscsi1: /dev/disk/by-id/ata-X,backup=0,size=256G\n'
         'scsi2: big:vm-304-disk-1,backup=0,size=48G\n#qmdump#map:scsi0:drive-scsi0:big:raw:\n',
}
CONFIG = '''
backup_storage = "backups"
target_storages = ["fast", "big"]
wait_for_services = ["offsite.service"]
avoid_timers = ["offsite.timer"]
[guests.301]
expect = ["file:opt/app/compose.yml", "dir:opt/app/db", "sqlite:opt/app/app.db"]
check = "{w}/check.sh"
compare_with_live = true
[guests.302]
check = "{w}/check.sh"
[guests.304]
[guests.303]
'''


def load_module(w):
    """The program under test, with all paths pointing into the fake host and short waiting times."""
    spec = importlib.util.spec_from_file_location('pve_restore_test', MODULE)
    m = importlib.util.module_from_spec(spec)
    sys.modules['pve_restore_test'] = m
    spec.loader.exec_module(m)
    m.PVE, m.STATE_DIR, m.RUN_DIR, m.PROC, m.DEV = f'{w}/pve', f'{w}/state', f'{w}/run', f'{w}/proc', f'{w}/dev'
    m.QEMU_PID, m.ENABLED_FILE = f'{w}/qemu-%d.pid', f'{w}/enabled'
    m.TICK, m.SERVICES_TIME, m.RESTORE_ABORT_TIME = 0.05, 0.3, 10
    m.cfg = m.load_config(f'{w}/config.toml')
    m.cfg.max_wait_minutes, m.cfg.boot_timeout_minutes = 0, 0.005
    m.filesystems = lambda device: [(0, 4096)]
    m.log = lambda text: None

    def ismount(path):
        with open(f'{w}/world.json') as f:
            return path in json.load(f)['mounts']

    m.os.path.ismount = ismount
    return m


class Host(unittest.TestCase):
    """A fake host with four guests. After every test: nothing but the copy may have changed."""
    real_changes_expected = False

    def setUp(self):
        w = self.w = tempfile.mkdtemp(prefix='prt-')
        self.addCleanup(shutil.rmtree, w)
        for d in ('bin', 'pve/nodes/n1/qemu-server', 'pve/nodes/n1/lxc', 'pve/firewall', 'backups/dump', 'state', 'run', 'dev',
                  'proc', 'content/opt/app/db'):
            os.makedirs(f'{w}/{d}')
        for kind in ('qemu-server', 'lxc'):
            os.symlink(f'nodes/n1/{kind}', f'{w}/pve/{kind}')
        for c in COMMANDS:
            os.symlink(f'{HERE}/fake_pve.py', f'{w}/bin/{c}')
        self.world = {
            'pools': {'vgfast': {'size': 200 * G, 'data': 0.0, 'meta': 1.2}, 'vgbig': {'size': 1000 * G, 'data': 30.0, 'meta': 1.4}},
            'storages': {'fast': 'active', 'big': 'active'}, 'status': {}, 'archives': {}, 'loops': {}, 'mounts': {},
            'lvs': {'vgbig/vm-304-disk-1': 5}, 'live': {'count_items': 500},
            'copy': {'ok_root_writable': 1, 'count_items': 495, 'containers_running': 3, 'containers_expected': 3},
        }
        self.put('pve/storage.cfg', f'dir: backups\n\tpath {w}/backups\n\tcontent backup\n\n'
                 'lvmthin: fast\n\tthinpool data\n\tvgname vgfast\n\tcontent images\n\n'
                 'lvmthin: big\n\tthinpool data\n\tvgname vgbig\n\tcontent images\n')
        for vmid, text in GUESTS.items():
            self.put(f'pve/qemu-server/{vmid}.conf', text.split('#qmdump')[0])
            self.world['status'][str(vmid)] = 'running'
            self.world['lvs'][f'vgbig/vm-{vmid}-disk-0'] = 5
            name = self.archive(vmid)
            self.put(f'backups/dump/{name}', 'x' * 2000)
            self.age(f'backups/dump/{name}', 6 * 3600)
            self.world['archives'][name] = text
        self.put('pve/.vmlist', '{"ids":{"301": {}}}')
        self.memory(9000)
        self.put('check.sh', 'echo end=1\n')
        self.put('config.toml', CONFIG.replace('{w}', w))
        self.put('content/opt/app/compose.yml', 'x')
        self.put('content/opt/app/db/x', 'x')
        with contextlib.closing(sqlite3.connect(f'{w}/content/opt/app/app.db')) as db:
            db.execute('create table t(a)')
            db.commit()
        usage = shutil.disk_usage(w)
        for p in (mock.patch.dict(os.environ, PATH=f'{w}/bin:{os.environ["PATH"]}', FAKE_PVE=w),
                  mock.patch.object(shutil, 'disk_usage', lambda p: usage._replace(free=60 * 10**9)),
                  mock.patch.object(os.path, 'ismount', os.path.ismount)):
            p.start()
            self.addCleanup(p.stop)
        self.m = load_module(w)
        self.save()
        self.before = self.real_things()

    @staticmethod
    def archive(vmid):
        return f'vzdump-qemu-{vmid}-2026_01_01-03_00_00.vma.zst'

    def put(self, path, text):
        path = f'{self.w}/{path}'
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w') as f:
            f.write(text)

    def get(self, path):
        with open(f'{self.w}/{path}') as f:
            return f.read()

    def exists(self, path):
        return os.path.lexists(f'{self.w}/{path}')

    def age(self, path, seconds):
        t = time.time() - seconds
        os.utime(f'{self.w}/{path}', (t, t))

    def memory(self, available, swap=1000):
        self.put('proc/meminfo', f'MemTotal: 1 kB\nMemAvailable:   {available * 1024} kB\nSwapCached: 5 kB\n'
                 f'SwapTotal:      {8191 * 1024} kB\nSwapFree:       {(8191 - swap) * 1024} kB\n')

    def process(self, *args):
        self.put('proc/4711/cmdline', '\0'.join(args) + '\0')

    def save(self):
        self.put('world.json', json.dumps(self.world))

    def now(self):
        return json.loads(self.get('world.json'))

    def history(self):
        return json.loads(self.get('state/history.json'))

    def calls(self):
        return [json.loads(x) for x in self.get('calls').splitlines()] if self.exists('calls') else []

    def modifying(self):
        return [c for c in self.calls() if c[0] == 'qm' and c[1] in ('create', 'set', 'start', 'stop', 'destroy')]

    def verbs(self):
        return [c[1] for c in self.modifying()]

    def real_things(self):
        """Everything that must never change: configurations, backups, status and disks of the real guests."""
        things = {}
        for d in ('backups/dump', 'pve/qemu-server'):
            for f in os.listdir(f'{self.w}/{d}'):
                if not f.startswith('99'):
                    things[f'{d}/{f}'] = (self.get(f'{d}/{f}'), os.stat(f'{self.w}/{d}/{f}').st_mtime_ns)
        w = self.now()
        things['status'] = {k: v for k, v in w['status'].items() if not k.startswith('99')}
        things['lvs'] = {k: v for k, v in w['lvs'].items() if '-99' not in k}
        return things

    def go(self, guest=301, **world):
        """One complete run; returns the content of last.json."""
        self.world.update(world)
        self.save()
        self.m.state = self.m.State()
        self.code = self.m.do_run(guest)
        return json.loads(self.get('state/last.json'))

    def tearDown(self):
        if not self.real_changes_expected:
            self.assertEqual(self.before, self.real_things(), 'REAL DATA HAS CHANGED')
        self.assertFalse(self.exists('FORBIDDEN'), self.exists('FORBIDDEN') and self.get('FORBIDDEN'))
        for c in self.modifying():
            self.assertFalse({'--force', '--purge', '--skiplock', '--start', '--destroy-unreferenced-disks'} & set(c))

    def assertClean(self):
        """No trace of a copy is left."""
        w = self.now()
        self.assertFalse([x for x in w['lvs'] if '-99' in x])
        self.assertFalse(w['loops'] or w['mounts'] or w.get('dm'))
        self.assertFalse([f for f in os.listdir(f'{self.w}/pve/qemu-server') if f.startswith('99')])
        self.assertFalse([f for f in os.listdir(f'{self.w}/state') if f.startswith(('work', 'copy'))])

    def assertUntouched(self, result, word):
        """Skipped for this reason, and not a single modifying command was run."""
        self.assertEqual((result['result'], self.code), ('skipped', 0), result)
        self.assertIn(word, result['reason'])
        self.assertEqual(self.modifying(), [])

    def assertFailedRun(self, result, word):
        self.assertEqual((result['result'], self.code), ('failed', 1), result)
        self.assertIn(word, result['error'])


class GoodRuns(Host):
    def test_all_guests(self):
        for vmid in GUESTS:
            with self.subTest(vmid):
                r = self.go(vmid)
                self.assertEqual((r['result'], r.get('scope'), self.code), ('ok', 'full', 0), r)
                self.assertClean()
        self.assertTrue(self.exists('state/last_ok'))
        self.assertFalse(self.exists('state/last_error'))

    def test_settings_of_the_copy(self):
        self.go(301)
        create = ' '.join(self.modifying()[0])
        for x in ('--onboot 0', '--memory 1536', '--balloon 0', '--net0 virtio,bridge=vmbr0,link_down=1',
                  '--net1 virtio,bridge=vmbr0,link_down=1', '--bwlimit', '--unique 1', '--tags restore-test'):
            self.assertIn(x, create)

    def test_hardware_is_removed(self):
        for vmid, keys in ((303, {'usb0', 'serial0', 'startup'}), (304, {'hostpci0'})):
            with self.subTest(vmid):
                self.go(vmid)
                removed = [c[-1] for c in self.modifying() if c[1] == 'set' and c[3] == '--delete'][-1]
                self.assertEqual(set(removed.split(',')), keys)

    def test_little_memory_checks_disks_only(self):
        self.memory(2000)
        r = self.go()
        self.assertEqual((r['result'], r['scope']), ('ok', 'limited'))
        self.assertNotIn('start', self.verbs())
        self.assertClean()

    def test_order(self):
        self.assertEqual(self.m.next_guest({}), 301)
        self.assertEqual(self.m.next_guest({'301': {'attempt': 5}}), 302)
        self.assertEqual(self.m.next_guest({'301': {'attempt': 5}, '302': {'attempt': 6}, '304': {'attempt': 7}, '303': {'attempt': 4}}), 303)

    def test_result_contains_no_check_output(self):
        r = self.go(copy={'ok_x': 1, 'Secret text': 1})
        self.assertNotIn('Secret', json.dumps(r))

    def test_not_enabled(self):
        with mock.patch.object(os, 'geteuid', lambda: 0), \
                mock.patch.object(sys, 'argv', ['x', '--config', f'{self.w}/config.toml']):
            self.assertEqual(self.m.main(), 0)
        self.assertEqual(self.calls(), [])

    def test_dry_run_changes_nothing(self):
        os.rmdir(f'{self.w}/state')
        self.assertEqual(self.m.dry_run(None), 0)
        self.assertFalse(self.exists('state'))
        self.assertEqual({c[0] for c in self.calls()} - {'pvesm', 'lvs', 'systemctl'}, set())

    def test_status(self):
        self.assertEqual(self.m.show_status(), 1)
        self.go()
        self.assertEqual(self.m.show_status(), 0)
        self.go(copy={'ok_x': 0})
        self.assertEqual(self.m.show_status(), 1)


class BadMoments(Host):
    def test_running_jobs(self):
        for args, word in ((('/usr/bin/perl', '/usr/bin/vzdump', '301'), 'vzdump'),
                           (('task UPID:n1:0001:0002:0003:vzdump:301:root@pam:',), 'vzdump'),
                           (('task UPID:n1:0001:0002:0003:qmigrate:301:root@pam:',), 'qmigrate'),
                           (('/usr/bin/perl', '-T', '/usr/sbin/qmrestore', 'x'), 'qmrestore'),
                           (('/usr/bin/perl', '/usr/sbin/qm', 'clone', '301', '200'), 'qm')):
            with self.subTest(args):
                self.process(*args)
                self.assertUntouched(self.go(), word)

    def test_console_is_harmless(self):
        self.process('task UPID:n1:0001:0002:0003:vncproxy:301:root@pam:')
        self.assertEqual(self.go()['result'], 'ok')

    def test_guest_is_locked(self):
        self.put('pve/qemu-server/302.conf', 'lock: backup\n')
        self.before = self.real_things()
        self.assertUntouched(self.go(), 'locked')

    def test_reboot_is_due(self):
        self.assertUntouched(self.go(timers=[{'unit': 'weekly-reboot.timer', 'next': (time.time() + 3600) * 1e6}]), 'reboot')

    def test_avoided_timer(self):
        self.assertUntouched(self.go(timers=[{'unit': 'offsite.timer', 'next': (time.time() + 6000) * 1e6}]), 'due soon')
        self.assertEqual(self.go(timers=[{'unit': 'offsite.timer', 'next': (time.time() + 9000) * 1e6}])['result'], 'ok')

    def test_service_is_running(self):
        for s in ('activating', 'active', 'deactivating', 'reloading'):
            with self.subTest(s):
                self.assertUntouched(self.go(services={'offsite.service': s}), 'offsite.service')
        self.assertEqual(self.go(services={'offsite.service': 'failed'})['result'], 'ok')

    def test_service_is_unclear(self):
        self.assertUntouched(self.go(services={'offsite.service': None}), 'state unclear')
        self.assertUntouched(self.go(services={}, systemctl_silent=1), 'state unclear')

    def test_waits_until_service_is_done(self):
        self.m.cfg.max_wait_minutes = 1
        until = time.time() + 1.5
        r = self.go(services={'offsite.service': 'activating'}, services_until=until)
        self.assertEqual(r['result'], 'ok', r)
        self.assertGreater(os.stat(f'{self.w}/state/runs/{r["marker"]}.log').st_mtime, until)

    def test_waits_for_a_limited_time(self):
        self.m.cfg.max_wait_minutes = 1 / 60
        begin = time.monotonic()
        self.assertUntouched(self.go(services={'offsite.service': 'active'}), 'offsite.service')
        self.assertTrue(1 <= time.monotonic() - begin < 10)

    def test_stop_while_waiting_is_no_failure(self):
        self.m.cfg.max_wait_minutes = 1
        sleep = time.sleep
        with mock.patch.object(time, 'sleep', lambda s: (self.m.on_signal(15, None), sleep(s))):
            self.assertUntouched(self.go(services={'offsite.service': 'active'}), 'stopped')

    def test_looks_again_right_before_the_restore(self):
        original = self.m.snapshot_of_host

        def photo():
            self.process('/usr/bin/perl', '/usr/bin/vzdump', '301')
            return original()

        self.m.snapshot_of_host = photo
        self.assertUntouched(self.go(), 'vzdump')

    def test_blackout_times(self):
        self.m.cfg.blackout_times = ['04:00', '13:00']

        def minutes(clock):
            return round(self.m.seconds_to_blackout(datetime.datetime.fromisoformat('2026-01-07T' + clock).timestamp()) / 60)

        self.assertEqual([minutes(x) for x in ('11:05', '12:30', '12:45', '13:01', '23:00')], [85, 0, -15, 869, 270])

    def test_too_late(self):
        self.m.seconds_to_blackout = lambda now=None: 600
        self.assertUntouched(self.go(), 'not enough time')

    def test_backup_is_too_big_for_the_time_left(self):
        self.m.time_needed = lambda archive: 91 * 60
        self.assertUntouched(self.go(), 'not enough time for guest')
        self.assertNotIn('attempt', self.history()['301'])

    def test_not_enough_space(self):
        pools = {'vgfast': {'size': 200 * G, 'data': 70.0, 'meta': 1}, 'vgbig': {'size': 1000 * G, 'data': 78.0, 'meta': 1}}
        self.assertUntouched(self.go(pools=pools), 'not enough space')
        self.assertIn('attempt', self.history()['301'])
        pools = {'vgfast': {'size': 200 * G, 'data': 0, 'meta': 79.99}, 'vgbig': {'size': 1000 * G, 'data': 1, 'meta': 81}}
        self.assertUntouched(self.go(pools=pools), 'not enough space')

    def test_full_disk_size_counts(self):
        self.assertEqual(self.m.choose_storage(100 * G)[0], 'fast')
        self.assertEqual(self.m.choose_storage(170 * G)[0], 'big')

    def test_unmounted_backup_folder(self):
        r = self.go()
        shutil.move(f'{self.w}/backups/dump', f'{self.w}/away')
        try:
            r = self.go()
        finally:
            shutil.move(f'{self.w}/away', f'{self.w}/backups/dump')
        self.assertFailedRun(r, 'unreadable')


class Archives(Host):
    def change(self, old, new, vmid=301):
        self.assertIn(old, self.world['archives'][self.archive(vmid)])
        self.world['archives'][self.archive(vmid)] = self.world['archives'][self.archive(vmid)].replace(old, new)

    def test_age(self):
        name = f'backups/dump/{self.archive(301)}'
        self.age(name, 600)
        self.before = self.real_things()
        self.assertUntouched(self.go(), 'less than an hour')
        self.age(name, 9 * 86400)
        self.before = self.real_things()
        self.assertFailedRun(self.go(), '9 days old')
        self.assertEqual(self.modifying(), [])

    def test_missing_or_empty(self):
        name = f'backups/dump/{self.archive(301)}'
        self.put(name, '')
        self.age(name, 7200)
        self.before = self.real_things()
        self.assertFailedRun(self.go(), 'is empty')
        os.unlink(f'{self.w}/{name}')
        self.before = self.real_things()
        self.assertFailedRun(self.go(), 'no backup of 301')

    def test_newest_of_all_formats(self):
        for name in ('vzdump-qemu-301-2026_01_03-03_00_00.vma.gz', 'vzdump-qemu-301-2026_01_04-03_00_00.vma.zst.notes',
                     'vzdump-qemu-1010-2026_01_05-03_00_00.vma.zst', 'vzdump-lxc-301-2026_01_05-03_00_00.tar.zst'):
            self.put(f'backups/dump/{name}', 'x' * 2000)
            self.age(f'backups/dump/{name}', 7200)
        self.before = self.real_things()
        self.assertEqual(self.m.newest_archive(301)['file'], 'vzdump-qemu-301-2026_01_03-03_00_00.vma.gz')

    def test_unusual_archives_are_not_restored(self):
        for old, new, word in (('big:vm-301-disk-0', '/dev/sdb', 'passed through'),
                               ('#qmdump#map:scsi0', '#qmdump#map:scsi5', 'not part of the archive'),
                               ('agent: 1', 'template: 1', 'unusual'),
                               ('agent: 1', 'agent: 1\n???', 'unusual'),
                               ('ide2: none', 'ide2: big:vm-301-cloudinit', 'cloud-init'),
                               (',size=32G', ',size=32G,backup=0', 'contradicts')):
            with self.subTest(word):
                original = self.world['archives'][self.archive(301)]
                self.change(old, new)
                self.assertUntouched(self.go(), word)
                self.world['archives'][self.archive(301)] = original

    def test_dangerous_keys_are_removed(self):
        self.change('agent: 1', 'args: -x\nhookscript: local:x\nvirtiofs0: d\nparallel0: /dev/x\nrng0: s\naudio0: x\nvga: std')
        self.assertEqual(self.go()['result'], 'ok')
        removed = next(c for c in self.modifying() if c[1] == 'set')[-1].split(',')
        self.assertEqual(set(removed), {'args', 'hookscript', 'virtiofs0', 'parallel0', 'rng0', 'audio0'})

    def test_no_start_if_something_dangerous_remains(self):
        for vmid, world, word in ((304, {'set_has_no_effect': 1}, 'hostpci0 is not allowed'),
                                  (301, {'after_restore': {'net1': 'virtio,bridge=vmbr0'}}, 'net1 is not unplugged'),
                                  (301, {'after_restore': {'onboot': '1'}}, 'onboot'),
                                  (301, {'after_restore': {'memory': '9999'}}, 'memory')):
            with self.subTest(word):
                self.assertFailedRun(self.go(vmid, **{'set_has_no_effect': 0, 'after_restore': {}, **world}), word)
                self.assertNotIn('start', self.verbs())
                self.assertClean()

    def test_cd_is_ejected(self):
        self.change('ide2: none', 'ide2: local:iso/x.iso')
        self.assertEqual(self.go()['result'], 'ok')
        self.assertIn(['qm', 'set', '9940', '--ide2', 'none,media=cdrom'], self.modifying())


class Protection(Host):
    def note(self, target=9940, source=301, marker=MARKER):
        self.put('state/copy.json', json.dumps({'target': target, 'source': source, 'marker': marker}))

    def leftover(self, **changes):
        """A copy left behind by an earlier run, optionally with something odd about it."""
        self.note()
        c = {'description': f'x restore-test-marker {MARKER}', 'name': 'restore-test-301', 'tags': 'restore-test',
             'scsi0': 'big:vm-9940-disk-0,size=1G', **changes}
        text = f'#{c.pop("description")}\n' + ''.join(f'{k}: {v}\n' for k, v in c.items() if v)
        self.put('pve/qemu-server/9940.conf', text)
        self.world['lvs']['vgbig/vm-9940-disk-0'] = 5
        self.world['status']['9940'] = 'running'
        return text

    def test_leftover_is_removed(self):
        self.leftover()
        r = self.go()
        self.assertEqual((r['result'], r['removed_debris']), ('ok', 9940))
        self.assertClean()

    def test_devices_on_a_leftover_are_released(self):
        self.leftover()
        disk, foreign = f'{self.w}/dev/vgbig/vm-9940-disk-0', f'{self.w}/dev/vgbig/vm-301-disk-0'
        self.put('dev/vgbig/vm-9940-disk-0', '')
        self.world['loops'] = {'/dev/loop8': os.path.realpath(disk), '/dev/loop9': os.path.realpath(foreign)}
        self.world['dm'] = {'restore-test-9940': 1}
        self.save()
        self.assertEqual(self.m.do_run(None, True), 0)
        w = self.now()
        self.assertEqual((w['dm'], list(w['loops'])), ({}, ['/dev/loop9']))     # only what belongs to the copy
        self.assertFalse(self.exists('pve/qemu-server/9940.conf'))

    def test_anything_odd_is_left_alone(self):
        for name, change in {
            'no marker': {'description': 'x'},
            'other marker': {'description': 'restore-test-marker RT-20260101080000-ffffffffffffffff'},
            'two markers': {'description': f'restore-test-marker {MARKER} restore-test-marker {MARKER}'},
            'no tag': {'tags': ''}, 'renamed': {'name': 'important'},
            'disk of a real VM': {'scsi1': 'big:vm-301-disk-0,size=1G'}, 'passthrough': {'scsi1': '/dev/sdb'},
            'similar ID': {'scsi1': 'big:vm-99401-disk-0'}, 'foreign unused disk': {'unused0': 'big:vm-302-disk-0'},
            'protected': {'protection': '1'}, 'locked': {'lock': 'create'}, 'file': {'scsi1': 'NAS:9940/vm-9940-disk-0.raw'},
        }.items():
            with self.subTest(name):
                text = self.leftover(**change)
                self.assertFailedRun(self.go(), 'left in place')
                self.assertEqual(text, self.get('pve/qemu-server/9940.conf'))
                self.assertIn('vgbig/vm-9940-disk-0', self.now()['lvs'])
                self.assertEqual(self.modifying(), [])
                self.assertTrue(self.exists('state/copy.json'))

    def test_copy_with_a_snapshot_is_left_alone(self):
        self.put('pve/qemu-server/9940.conf', self.leftover() + '[snap]\nx: 1\n')
        self.assertFailedRun(self.go(), 'left in place')
        self.assertEqual(self.modifying(), [])

    def test_leftover_is_removed_despite_a_changed_configuration(self):
        for change in ({'guests': {302: self.m.Guest(302)}}, {'test_ids': [8000, 8009]}, {'target_storages': ['fast']}):
            with self.subTest(change):
                self.leftover()
                self.put('state/copy.json', json.dumps({'target': 9940, 'source': 301, 'marker': MARKER, 'test_ids': [9940, 9949],
                                                        'target_storages': ['fast', 'big']}))
                self.save()
                with mock.patch.multiple(self.m.cfg, **change):
                    self.assertEqual(self.m.do_run(None, True), 0)
                self.assertClean()

    def test_cleanup_with_a_broken_configuration(self):
        self.leftover()
        self.put('state/copy.json', json.dumps({'target': 9940, 'source': 301, 'marker': MARKER, 'test_ids': [9940, 9949],
                                                'target_storages': ['fast', 'big']}))
        self.save()
        self.put('config.toml', 'this is not TOML')
        old = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
        self.addCleanup(lambda: [signal.signal(s, h) for s, h in old.items()])
        with mock.patch.object(os, 'geteuid', lambda: 0), \
                mock.patch.object(sys, 'argv', ['x', '--cleanup', '--config', f'{self.w}/config.toml']):
            self.assertEqual(self.m.main(), 0)
        self.assertClean()

    def test_note_with_an_invalid_range(self):
        for ids in ([300, 310], [9940, 9999], [1, 5], 'x', [9940]):
            with self.subTest(ids):
                self.put('state/copy.json', json.dumps({'target': 301, 'source': 302, 'marker': MARKER, 'test_ids': ids}))
                self.assertFailedRun(self.go(), 'SAFETY')
                self.assertEqual(self.modifying(), [])

    def test_real_guest_uses_a_disk_of_the_copy(self):
        self.leftover()
        self.put('pve/qemu-server/302.conf', GUESTS[302].split('#')[0] + 'scsi5: big:vm-9940-disk-0\n')
        self.before = self.real_things()
        self.assertFailedRun(self.go(), 'uses disks of the copy')
        self.assertEqual(self.modifying(), [])

    def test_disks_without_configuration_are_left_alone(self):
        self.note()
        self.assertFailedRun(self.go(lvs={**self.world['lvs'], 'vgbig/vm-9940-disk-0': 5}), 'without a configuration')
        self.assertIn('vgbig/vm-9940-disk-0', self.now()['lvs'])
        self.assertEqual(self.modifying(), [])

    def test_note_names_a_real_guest(self):
        for target in (301, '301', '9940 301', '99400', None):
            with self.subTest(target):
                self.note(target)
                self.assertFailedRun(self.go(), 'SAFETY')
                self.assertEqual(self.modifying(), [])

    def test_note_is_unreadable(self):
        for text in ('{', '[]', '{"target": 9940}'):
            with self.subTest(text):
                self.put('state/copy.json', text)
                self.assertFailedRun(self.go(), 'unreadable')
        self.assertIn('unreadable', self.get('state/last_error'))

    def test_occupied_ids_are_skipped(self):
        self.put('pve/qemu-server/9940.conf', 'name: important\n')
        self.put('pve/firewall/9942.fw', '')
        self.put('pve/nodes/n1/lxc/9943.conf', 'x: 1\n')
        self.put('pve/.vmlist', '{"ids":{"9944": {}}}')
        r = self.go(lvs={**self.world['lvs'], 'vgbig/vm-9941-disk-0': 5, 'othervg/vm-9945-disk-0': 5})
        self.assertEqual((r['result'], r['target']), ('ok', 9946))
        self.assertEqual(self.get('pve/qemu-server/9940.conf'), 'name: important\n')
        self.assertIn('vgbig/vm-9941-disk-0', self.now()['lvs'])
        self.assertIn('9940', self.get('state/last_warning'))

    def test_no_free_id(self):
        for vmid in range(9940, 9950):
            self.put(f'pve/qemu-server/{vmid}.conf', 'name: x\n')
        self.assertUntouched(self.go(), 'no free test ID')

    def test_unreachable_storage(self):
        self.assertUntouched(self.go(storages={'fast': 'active', 'big': 'active', 'nas': 'inactive'}), 'unreachable')

    def test_modify_refuses(self):
        for args in ((301, 302, MARKER, 'stop'), ('9940;rm', 301, MARKER, 'stop'), ('09940', 301, MARKER, 'stop'),
                     ('9940\n', 301, MARKER, 'stop'), (9939, 301, MARKER, 'destroy'), (9950, 301, MARKER, 'destroy'),
                     (9940, 9940, MARKER, 'stop'), (9940, 999, MARKER, 'create'), (9940, 301, MARKER, 'destroy'),
                     (9940, 301, MARKER, 'template'), (9940, 301, MARKER, 'create', '--force', 1),
                     (9940, 301, MARKER, 'create', '--start', 1), (9940, 301, MARKER, 'create', '--start=1'),
                     (9940, 301, MARKER, 'destroy', '--purge'), (9940, 301, MARKER, 'stop', '-skiplock'),
                     (9940, 301, MARKER, 'destroy', '--destroy-unreferenced-disks', 1)):
            with self.subTest(args), self.assertRaises(self.m.Failed):
                self.m.modify(*args)
        self.assertEqual(self.modifying(), [])

    def test_modify_checks_the_id_first(self):
        for target in (303, 301, 9939, 9950, 99400, '09940'):
            for verb in ('create', 'set', 'start', 'stop', 'destroy'):
                with self.subTest((target, verb)), self.assertRaisesRegex(self.m.Failed, 'target ID is not within'):
                    self.m.modify(target, 302, MARKER, verb)

    def test_forbidden_options_even_for_our_copy(self):
        self.leftover()
        self.save()
        for args in (('destroy', '--purge'), ('stop', '--skiplock'), ('set', '--force', 1)):
            with self.subTest(args), self.assertRaisesRegex(self.m.Failed, 'forbidden option'):
                self.m.modify(9940, 301, MARKER, *args)
        with self.assertRaisesRegex(self.m.Failed, 'command not allowed'):
            self.m.modify(9940, 301, MARKER, 'template')
        with self.assertRaisesRegex(self.m.Failed, 'no longer free'):
            self.m.modify(9940, 301, MARKER, 'create')

    def test_only_own_work_folders_are_deleted(self):
        link = f'{self.w}/state/work-{MARKER}'
        os.symlink(f'{self.w}/backups', link)
        elsewhere = f'{self.w}/backups/work-{MARKER}'       # the right name, but not in our folder
        os.mkdir(elsewhere)
        for path in (f'{self.w}/backups', f'{self.w}/state', link, f'{link}/../../backups', elsewhere):
            with self.subTest(path), self.assertRaises(self.m.Failed):
                self.m.remove_work_folder(path)
        os.unlink(link)

    def test_change_of_a_real_guest_raises_an_alarm(self):
        self.real_changes_expected = True
        self.assertFailedRun(self.go(real_guest_changes=1), 'ALARM, changed during the run: config n1/qemu-server/302')
        self.assertClean()

    def test_symlink_does_not_lead_to_the_host(self):
        os.unlink(f'{self.w}/content/opt/app/compose.yml')
        os.symlink('/etc/passwd', f'{self.w}/content/opt/app/compose.yml')
        self.assertFailedRun(self.go(), 'file:opt/app/compose.yml')

    def test_database_log_does_not_lead_to_the_host(self):
        for target in ('/dev/zero', f'{self.w}/config.toml'):
            with self.subTest(target):
                os.symlink(target, f'{self.w}/content/opt/app/app.db-wal')
                self.assertFailedRun(self.go(), 'database app.db')
                os.unlink(f'{self.w}/content/opt/app/app.db-wal')
        self.assertClean()


class Disks(Host):
    def test_damaged(self):
        self.assertFailedRun(self.go(e2fsck=4), 'e2fsck 4')
        self.assertNotIn('start', self.verbs())
        self.assertClean()

    def test_open_journal_is_normal(self):
        r = self.go(**OPEN_JOURNAL)
        self.assertEqual((r['result'], r['scope'], r['disks']['open_journals'], r['disks']['checked']), ('ok', 'full', 1, 1))
        self.assertTrue(all('mapper' in c[-1] for c in self.calls() if c[0] == 'e2fsck'))
        self.assertClean()

    def test_open_journal_with_damage(self):
        r = self.go(**OPEN_JOURNAL, e2fsck_y_code=1,
                    e2fsck_y="Entry 'private.pdf' in /a (13) has deleted/unused inode 16.  Clear? yes\n")
        self.assertFailedRun(r, 'deleted/unused')
        self.assertNotIn('private', json.dumps(r))
        self.assertNotIn('start', self.verbs())
        self.assertClean()

    def test_still_damaged_after_the_journal(self):
        self.assertFailedRun(self.go(**OPEN_JOURNAL, e2fsck_after=4), 'after replaying the journal')
        self.assertClean()

    def test_overlay_is_full(self):
        self.assertFailedRun(self.go(**OPEN_JOURNAL, overlay_full=1), 'overlay is full')
        self.assertClean()

    def test_no_space_for_the_overlay(self):
        usage = shutil.disk_usage(self.w)
        with mock.patch.object(shutil, 'disk_usage', lambda p: usage._replace(free=8 * 10**9)):
            r = self.go(**OPEN_JOURNAL)
        self.assertEqual((r['result'], r['scope'], r['disks']['checked']), ('ok', 'limited', 0))
        self.assertIn('not enough disk space', r['reason'])

    def test_errors_recorded_by_the_kernel(self):
        for text in ('Filesystem state:         clean with errors\n', 'Filesystem state:         clean\nFS Error count:           5\n'):
            with self.subTest(text):
                self.assertFailedRun(self.go(dumpe2fs=text), 'kernel has recorded errors')
        self.assertEqual(self.go(dumpe2fs='Errors behavior:          Continue\nFilesystem state:         clean\n')['result'], 'ok')

    def test_filesystem_is_missing(self):
        self.m.cfg.guests[301].min_filesystems = 2
        self.assertFailedRun(self.go(), 'only 1 of 2 filesystems')

    def test_guest_without_ext_filesystem(self):
        self.m.filesystems = lambda device: []
        self.assertFailedRun(self.go(304), 'only 0 of 1')
        self.m.cfg.guests[304].min_filesystems = 0
        r = self.go(304)
        self.assertEqual((r['result'], r['scope']), ('ok', 'limited'))

    def test_expected_files(self):
        for path in ('opt/app/compose.yml', 'opt/app/db/x'):
            with self.subTest(path):
                os.rename(f'{self.w}/content/{path}', f'{self.w}/hidden')
                self.assertFailedRun(self.go(), '1 of 3 expected files are missing')
                os.rename(f'{self.w}/hidden', f'{self.w}/content/{path}')

    def test_damaged_database(self):
        self.put('content/opt/app/app.db', 'this is not a database' * 100)
        self.assertFailedRun(self.go(), 'database app.db is damaged')
        self.assertClean()

    def test_mount_fails(self):
        self.assertFailedRun(self.go(mount_fails=1), 'mount')
        self.assertClean()

    def test_slow_loop_device(self):
        self.assertEqual(self.go(slow_loop=1)['result'], 'ok')
        self.assertClean()


class RunningCopy(Host):
    def test_does_not_boot(self):
        self.assertFailedRun(self.go(agent=0), 'does not boot')
        self.assertClean()

    def test_content(self):
        for copy, word in (({'ok_config': 0}, 'config failed'), ({'count_items': 0}, 'items is empty'),
                           ({'count_items': -1}, 'items cannot be queried'), ({'count_items': 50}, 'differs a lot'),
                           ({'containers_running': 2, 'containers_expected': 3}, 'only 2 of 3 containers'),
                           ({'containers_expected': 3}, 'only 0 of 3 containers')):
            with self.subTest(copy):
                self.assertFailedRun(self.go(copy=copy), word)
                self.assertClean()

    def test_script_did_not_finish(self):
        self.assertFailedRun(self.go(no_end=1), 'did not answer')

    def test_live_guest_is_only_asked_if_wanted(self):
        self.go(302)
        self.assertNotIn('302', [c[3] for c in self.calls() if c[:2] == ['qm', 'guest']])
        self.go(301)
        self.assertIn('301', [c[3] for c in self.calls() if c[:2] == ['qm', 'guest']])

    def test_copy_starved_of_memory_is_not_a_failure(self):
        slow = {'containers_running': 1, 'containers_expected': 3}
        r = self.go(copy={**slow, 'oom_kills': 2})
        self.assertEqual((r['result'], r['scope']), ('ok', 'limited'))
        self.assertFailedRun(self.go(copy={**slow, 'oom_kills': 0}), 'only 1 of 3')
        self.assertFailedRun(self.go(copy={**slow, 'oom_kills': 2, 'ok_config': 0}), 'config failed')

    def test_error_is_cleared_only_by_a_full_test(self):
        self.go(agent=0)
        self.memory(2000)
        self.assertEqual(self.go(agent=1)['scope'], 'limited')
        self.assertIn('does not boot', self.history()['301']['error'])
        self.memory(9000)
        self.go()
        self.assertNotIn('error', self.history()['301'])
        self.assertFalse(self.exists('state/last_error'))

    def test_host_runs_out_of_memory(self):
        original = self.m.memory_available_mb
        self.m.memory_available_mb = lambda: 300 if 'start' in self.verbs() else original()
        r = self.go()
        self.assertEqual(r['scope'], 'limited')
        self.assertIn('running out of memory', r['reason'])
        self.assertClean()

    def test_host_starts_swapping(self):
        original = self.m.swap_used_mb
        self.m.swap_used_mb = lambda: original() + (600 if 'start' in self.verbs() else 0)
        r = self.go()
        self.assertIn('swapping', r['reason'])
        self.assertClean()


class Interruptions(Host):
    def test_restore_fails(self):
        self.assertFailedRun(self.go(restore_fails=1), 'qm create failed')
        self.assertClean()

    def test_pool_fills_up_during_the_restore(self):
        self.assertFailedRun(self.go(restore_fills=85, restore_s=5), 'too full, restore aborted')
        self.assertClean()

    def test_time_is_up_during_the_restore(self):
        self.m.CHECKS_TIME = 0
        self.m.seconds_to_blackout = lambda now=None: 12
        with mock.patch.object(self.m, 'max', lambda a, b: a if b == 60 else max(a, b), create=True):
            r = self.go(restore_s=60)
        self.assertEqual((r['result'], self.code), ('skipped', 0))
        self.assertIn('time was up', r['reason'])
        self.assertIn('attempt', self.history()['301'])
        self.assertFalse(self.exists('state/last_error'))
        self.assertClean()

    def expire_after(self, word):
        original = self.m.run

        def f(cmd, *a, **k):
            result = original(cmd, *a, **k)
            if word in cmd and not self.m.state.cleaning:
                self.m.state.deadline = time.monotonic() - 1
            return result

        self.m.run = f

    def test_time_is_up_while_the_copy_boots(self):
        self.expire_after('ping')
        r = self.go(agent=0)
        self.assertEqual(r['result'], 'skipped', r)
        self.assertClean()

    def test_damage_is_reported_even_if_time_is_up(self):
        self.expire_after('e2fsck')
        self.assertFailedRun(self.go(e2fsck=4), 'e2fsck 4')
        self.assertClean()

    def test_unexpected_exception(self):
        self.m.check_disks = lambda *a: [][1]
        self.assertFailedRun(self.go(), 'IndexError')
        self.assertClean()

    def test_copy_cannot_be_stopped(self):
        with mock.patch.object(time, 'sleep', lambda s: None):
            self.assertFailedRun(self.go(stop_has_no_effect=1), 'cannot be stopped')
        self.assertNotIn('destroy', self.verbs())

    def test_cleanup_only(self):
        self.put(f'state/work-{MARKER}/x', '')
        self.put('state/work-important/x', '')
        self.assertEqual(self.m.do_run(None, True), 0)
        self.assertFalse(self.exists(f'state/work-{MARKER}'))
        self.assertTrue(self.exists('state/work-important/x'))

    def start_process(self, **world):
        self.world.update(world)
        self.save()
        code = ('import signal, sys; sys.path.insert(0, %r); sys.dont_write_bytecode = True\nimport test_restore_test as t\n'
                'm = t.load_module(%r)\nsignal.signal(signal.SIGTERM, m.on_signal)\nsys.exit(m.do_run(301))') % (HERE, self.w)
        p = subprocess.Popen([sys.executable, '-c', code], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(p.wait)
        return p

    def wait_for(self, verb):
        for _ in range(400):
            if verb in self.verbs():
                return time.sleep(0.4)
            time.sleep(0.05)
        self.fail(f'{verb} was not called')

    def test_signal_during_the_restore(self):
        p = self.start_process(restore_s=20)
        self.wait_for('create')
        p.send_signal(signal.SIGTERM)
        time.sleep(0.1)
        p.send_signal(signal.SIGTERM)
        self.assertEqual(p.wait(30), 0)
        self.assertEqual(json.loads(self.get('state/last.json'))['result'], 'skipped')
        self.assertNotIn('start', self.verbs())
        self.assertClean()

    def test_signal_while_the_copy_runs(self):
        p = self.start_process(start_s=3)
        self.wait_for('start')
        p.send_signal(signal.SIGTERM)
        self.assertEqual(p.wait(30), 0)
        self.assertEqual(json.loads(self.get('state/last.json'))['result'], 'skipped')
        self.assertClean()

    def test_killed_while_the_copy_runs(self):
        p = self.start_process(start_s=2)
        self.wait_for('start')
        p.kill()
        p.wait()
        time.sleep(2.2)
        self.assertEqual(self.m.do_run(None, True), 0)      # this is what ExecStopPost does
        self.assertClean()

    def test_power_failure_during_the_restore(self):
        p = self.start_process(power_failure=1)
        self.assertEqual(p.wait(30), -signal.SIGKILL)
        time.sleep(0.5)
        n = len(self.modifying())
        # The half-finished shell carries no marker yet: report it, do not delete it.
        self.assertFailedRun(self.go(power_failure=0, lvs=self.now()['lvs']), 'left in place')
        self.assertEqual(len(self.modifying()), n)


class Reports(Host):
    def test_skipped_run_keeps_the_alarm(self):
        self.go(agent=0)
        alarm = self.get('state/last_error')
        self.go(agent=1, services={'offsite.service': 'active'})
        self.assertEqual(self.get('state/last_error'), alarm)

    def test_skipped_run_reports_nothing_new(self):
        self.put('state/history.json', json.dumps({str(v): {'since': 1} for v in (301, 302, 303, 304)}))    # overdue
        self.assertUntouched(self.go(services={'offsite.service': 'active'}), 'offsite')
        self.assertFalse(self.exists('state/last_error'))

    def test_overdue(self):
        self.go()
        history = self.history()
        for h in history.values():
            if isinstance(h, dict):
                h['since'] = 1
        errors, warnings = self.m.overall_state(history, time.time())
        self.assertEqual(len(errors), 3)                    # every guest except 301
        history['302'].pop('since')                         # just added to the configuration
        self.assertEqual(len(self.m.overall_state(history, time.time())[0]), 2)
        history['301']['full_ok'] = 1
        self.assertEqual(len(self.m.overall_state(history, time.time())[1]), 1)


class Configuration(Host):
    def error(self, text):
        self.put('bad.toml', text)
        with self.assertRaises(ValueError) as e:
            self.m.load_config(f'{self.w}/bad.toml')
        return str(e.exception)

    def test_mistakes(self):
        head = 'backup_storage = "b"\ntarget_storages = ["t"]\n'
        for text, word in ((head, 'no guests'), (head + 'bridg = "x"\n[guests.301]\n', 'unknown setting "bridg"'),
                           (head + 'test_ids = [301, 305]\n[guests.301]\n', 'lies inside test_ids'),
                           (head + 'test_ids = [200, 300]\n[guests.301]\n', 'more than 20'),
                           (head + 'copy_memory_mb = true\n[guests.301]\n', 'must be of type int'),
                           (head + 'boot_timeout_minutes = 0\n[guests.301]\n', 'must be positive'),
                           (head + 'boot_timeout_minutes = 80\n[guests.301]\n', 'max_runtime_minutes must be more'),
                           (head + 'blackout_times = ["25:00"]\n[guests.301]\n', 'HH:MM'),
                           (head + '[guests.301]\nexpect = ["file:../etc/passwd"]\n', 'must look like'),
                           (head + '[guests.301]\nexpect = ["etc/passwd"]\n', 'must look like'),
                           (head + 'avoid_timers = ["x.service"]\n[guests.301]\n', 'not a .timer unit'),
                           (head + '[guests.abc]\n', 'not a VM ID'), ('[guests.301]\n', 'backup_storage')):
            with self.subTest(text):
                self.assertIn(word, self.error(text))

    def test_example(self):
        c = self.m.load_config(f'{HERE}/../examples/config.toml')
        self.assertTrue(c.guests)

    def test_unsupported_storages(self):
        self.put('pve/storage.cfg', self.get('pve/storage.cfg').replace('lvmthin: fast', 'zfspool: fast'))
        self.assertFailedRun(self.go(), 'only lvmthin is supported')
        self.put('pve/storage.cfg', self.get('pve/storage.cfg').replace('dir: backups', 'pbs: backups'))
        self.assertFailedRun(self.go(), 'Proxmox Backup Server')

    def test_unknown_storage_types_do_not_mix(self):
        self.put('pve/storage.cfg', 'dir: backups\n\tpath /srv/b\n\nMy_type-2: other\n\tpath /srv/other\n\n???\n\tpath /srv/third\n')
        self.assertEqual(self.m.dump_dir(), '/srv/b/dump')

    def test_missing_check_script_is_noticed_before_the_restore(self):
        os.unlink(f'{self.w}/check.sh')
        self.assertFailedRun(self.go(), 'check script')
        self.assertEqual(self.modifying(), [])

    def test_backup_folder(self):
        for text, folder in (('nfs: backups\n\tserver x\n', '/mnt/pve/backups/dump'),
                             ('dir: backups\n\tpath /srv/b\n\tcontent-dirs backup=vm/dumps,iso=i\n', '/srv/b/vm/dumps')):
            self.put('pve/storage.cfg', text)
            self.assertEqual(self.m.dump_dir(), folder)


class RealFilesystems(unittest.TestCase):
    """The parts that can be tried on real images without root."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix='prt-')
        self.addCleanup(shutil.rmtree, self.d)
        spec = importlib.util.spec_from_file_location('plain', MODULE)
        self.m = importlib.util.module_from_spec(spec)
        sys.modules['plain'] = self.m
        spec.loader.exec_module(self.m)
        self.env = dict(os.environ, PATH='/usr/sbin:/sbin:/usr/bin:/bin', LC_ALL='C.UTF-8')
        if not shutil.which('mke2fs', path=self.env['PATH']):
            self.skipTest('e2fsprogs is not installed')

    def sh(self, *args):
        return subprocess.run(args, env=self.env, capture_output=True, text=True, cwd=self.d)

    def debugfs(self, image, *commands):
        for c in commands:
            self.sh('debugfs', '-w', '-R', c, image)

    def test_judge_e2fsck(self):
        """Open journal, orphaned file and wrong totals are normal, everything else is damage."""
        with open(f'{self.d}/data', 'wb') as f:
            f.write(os.urandom(300000))
        with open(f'{self.d}/base.img', 'wb') as f:
            f.truncate(64 * 2**20)
        self.sh('mke2fs', '-q', '-t', 'ext4', '-b', '1024', '-F', 'base.img')
        self.debugfs('base.img', 'mkdir a', *[f'write data a/f{i}' for i in range(5)], 'write data g')
        inode = re.search(r'Inode: (\d+)', self.sh('debugfs', '-R', 'stat g', 'base.img').stdout)[1]
        block = self.sh('debugfs', '-R', 'bmap a 0', 'base.img').stdout.split()[-1]
        with open(f'{self.d}/base.img', 'rb') as f, open(f'{self.d}/block', 'wb') as out:
            f.seek(int(block) * 1024)
            out.write(f.read(1024))
        with open(f'{self.d}/journal', 'w') as f:
            f.write(f'jo\njw -b {block} block\njc\n')
        self.sh('debugfs', '-w', '-f', 'journal', 'base.img')
        self.assertIn('needs_recovery', self.sh('dumpe2fs', '-h', 'base.img').stdout)
        for name, commands, normal in (
            ('journal', (), True),
            ('totals', ('ssv free_blocks_count 40000', 'ssv free_inodes_count 99'), True),
            ('orphan', ('unlink g', f'sif <{inode}> links_count 0', f'ssv last_orphan {inode}'), True),
            ('entry without file', ('clri a/f3',), False),
            ('link count', (f'sif <{inode}> links_count 3',), False),
            ('bitmap', ('freeb 9000 200', 'setb 60000 50'), False),
            ('file without entry', ('unlink g',), False),
        ):
            with self.subTest(name):
                shutil.copy(f'{self.d}/base.img', f'{self.d}/x.img')
                self.debugfs('x.img', *commands)
                p = self.sh('e2fsck', '-f', '-y', '-E', 'no_optimize_extents', 'x.img')
                damage = self.m.judge_e2fsck(p.returncode, p.stdout)
                self.assertEqual(not damage, normal, p.stdout)
                self.assertNotIn('f3', damage)

    def test_partition_tables(self):
        """ext4 on a bare disk, in an MBR and in a GPT partition; a partition reaching beyond the disk is ignored."""
        fs = f'{self.d}/fs.img'
        with open(fs, 'wb') as f:
            f.truncate(8 * 2**20)
        self.sh('mke2fs', '-q', '-t', 'ext4', '-F', fs)
        self.assertEqual(self.m.filesystems(fs), [(0, 8 * 2**20)])
        with open(fs, 'rb') as f:
            content = f.read()

        def disk(parts):
            path = f'{self.d}/disk.img'
            with open(path, 'wb') as f:
                f.truncate(20 * 2**20)
                f.seek(2**20)
                f.write(content)
                for at, data in parts:
                    f.seek(at)
                    f.write(data)
            return path

        def mbr(first, count):
            return bytes(4) + b'\x83' + bytes(3) + struct.pack('<II', first, count)

        for name, parts in (
            ('MBR', [(446, mbr(2048, 16384) + mbr(30000, 99999999)), (510, b'\x55\xaa')]),
            ('GPT', [(512, b'EFI PART'), (512 + 72, struct.pack('<QII', 2, 128, 128)),
                     (1024, b'\x01' * 32 + struct.pack('<QQ', 2048, 2048 + 16383))]),
        ):
            with self.subTest(name):
                self.assertEqual(self.m.filesystems(disk(parts)), [(2**20, 8 * 2**20)])


if __name__ == '__main__':
    unittest.main()
