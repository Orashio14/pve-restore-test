#!/usr/bin/env python3
"""Tests with real loop devices, a real LVM inside the disk and a real device mapper snapshot. Needs root and lvm2.
Only uses files in a temporary folder and devices it creates itself. Run: sudo python3 tests/real_devices.py"""
import hashlib
import importlib.util
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
MIB = 2**20


def sh(*args, check=True):
    p = subprocess.run(args, capture_output=True, text=True, env=dict(os.environ, LC_ALL='C.UTF-8'))
    if check and p.returncode:
        raise RuntimeError(f'{args}: {p.stdout}{p.stderr}')
    return p.stdout.strip()


def digest(path):
    with open(path, 'rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


class RealDevices(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix='prt-real-')
        self.addCleanup(shutil.rmtree, self.d)
        spec = importlib.util.spec_from_file_location('pve_restore_test', f'{HERE}/../pve_restore_test.py')
        self.m = importlib.util.module_from_spec(spec)
        sys.modules['pve_restore_test'] = self.m
        spec.loader.exec_module(self.m)
        self.m.OVERLAY_SIZE, self.m.DISK_HEADROOM = 256 * MIB, 0

    def loop(self, *args):
        device = sh('losetup', '--find', '--show', *args)
        self.addCleanup(sh, 'losetup', '-d', device, check=False)
        return device

    def file(self, name, size):
        path = f'{self.d}/{name}'
        with open(path, 'wb') as f:
            f.truncate(size)
        return path

    def test_lvm_inside_a_partition(self):
        """The layout of a typical guest: GPT, a plain /boot and an LVM with two volumes."""
        disk = self.file('disk.img', 400 * MIB)
        with open(disk, 'r+b') as f:
            f.seek(512)
            f.write(b'EFI PART')
            f.seek(512 + 72)
            f.write(struct.pack('<QII', 2, 128, 128))
            f.seek(1024)
            for first, size in ((2048, 32 * MIB), (2048 + 65536, 300 * MIB)):
                f.write((b'\x01' * 32 + struct.pack('<QQ', first, first + size // 512 - 1)).ljust(128, b'\0'))
        boot = self.loop('--offset', str(MIB), '--sizelimit', str(32 * MIB), disk)
        sh('mke2fs', '-q', '-t', 'ext4', boot)
        pv = self.loop('--offset', str(33 * MIB), '--sizelimit', str(300 * MIB), disk)
        vg = f'prt{os.getpid()}'
        only = ['--devices', pv, '--driverloaded', 'n']     # never touches the host's device mapper
        sh('pvcreate', '-q', *only, pv)
        sh('vgcreate', '-q', *only, vg, pv)
        for name, size in (('root', '100M'), ('home', '60M')):
            sh('lvcreate', '-q', *only, '-an', '-Zn', '-Wn', '-n', name, '-L', size, vg)
        fd = os.open(disk, os.O_RDONLY)
        try:
            volumes = self.m.lvm_volumes(fd, 33 * MIB)
        finally:
            os.close(fd)
        self.assertEqual([n for _, n in volumes], [100 * MIB, 60 * MIB])
        expected = [(MIB, 32 * MIB)]
        for offset, size in volumes:
            sh('mke2fs', '-q', '-t', 'ext4', self.loop('--offset', str(33 * MIB + offset), '--sizelimit', str(size), disk))
            expected.append((33 * MIB + offset, size))
        os.sync()
        self.assertEqual(self.m.filesystems(disk), expected)

    def journal_image(self):
        """An ext4 whose journal still contains a transaction, like a backup of a running VM."""
        image = self.file('fs.img', 64 * MIB)
        sh('mke2fs', '-q', '-t', 'ext4', '-b', '1024', '-F', image)
        with open(f'{self.d}/data', 'wb') as f:
            f.write(os.urandom(300000))
        for c in ('mkdir a', f'write {self.d}/data a/f'):
            sh('debugfs', '-w', '-R', c, image)
        block = sh('debugfs', '-R', 'bmap a 0', image).split()[-1]
        with open(image, 'rb') as f, open(f'{self.d}/block', 'wb') as out:
            f.seek(int(block) * 1024)
            out.write(f.read(1024))
        with open(f'{self.d}/journal', 'w') as f:
            f.write(f'jo\njw -b {block} {self.d}/block\njc\n')
        sh('debugfs', '-w', '-f', f'{self.d}/journal', image)
        self.assertIn('needs_recovery', sh('dumpe2fs', '-h', image))
        return image

    def check(self, image):
        """Runs the real check and makes sure that not a single byte of the image has changed."""
        before = digest(image)
        loop = self.loop('--read-only', image)
        damage = self.m.check_with_journal(9940, loop, 64 * MIB, self.d)
        self.assertNotIn('restore-test-9940', sh('dmsetup', 'ls'))
        self.assertFalse(os.path.exists(f'{self.d}/overlay'))
        self.assertEqual(before, digest(image), 'THE DISK WAS MODIFIED')
        return damage

    @unittest.skipIf(subprocess.run(['dmsetup', 'version'], capture_output=True).returncode, 'no device mapper in this kernel')
    def test_journal_is_replayed_in_the_overlay_only(self):
        self.assertEqual(self.check(self.journal_image()), '')

    @unittest.skipIf(subprocess.run(['dmsetup', 'version'], capture_output=True).returncode, 'no device mapper in this kernel')
    def test_damage_is_found_through_the_overlay(self):
        image = self.journal_image()
        sh('debugfs', '-w', '-R', 'clri a/f', image)
        self.assertIn('deleted/unused', self.check(image))


if __name__ == '__main__':
    if os.geteuid():
        sys.exit('These tests need root.')
    unittest.main(verbosity=2)
