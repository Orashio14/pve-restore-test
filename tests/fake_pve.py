#!/usr/bin/env python3
"""Fake Proxmox VE commands for the tests, called through symlinks named qm, lvs, losetup, ...

The state of the fake host lives in $FAKE_PVE/world.json, every call is appended to $FAKE_PVE/calls. Anything a real
host would not survive (touching a guest outside the test IDs, repairing a disk directly, ...) is noted in
$FAKE_PVE/FORBIDDEN, which fails the test."""
import fcntl
import json
import os
import re
import signal
import sys
import time

ROOT = os.environ['FAKE_PVE']
CMD, ARGS = os.path.basename(sys.argv[0]), sys.argv[1:]
VG = {'fast': 'vgfast', 'big': 'vgbig'}
_lock = open(f'{ROOT}/world.lock', 'w')


def load():
    fcntl.flock(_lock, fcntl.LOCK_EX)
    with open(f'{ROOT}/world.json') as f:
        return json.load(f)


def store(w):
    with open(f'{ROOT}/world.new', 'w') as f:
        json.dump(w, f)
    os.replace(f'{ROOT}/world.new', f'{ROOT}/world.json')
    fcntl.flock(_lock, fcntl.LOCK_UN)


def forbidden(text):
    with open(f'{ROOT}/FORBIDDEN', 'a') as f:
        f.write(text + '\n')


def done(text='', code=0):
    sys.stdout.write(text)
    sys.stdout.flush()
    sys.exit(code)


def option(name):
    return ARGS[ARGS.index(name) + 1]


def conf(vmid):
    return f'{ROOT}/pve/qemu-server/{vmid}.conf'


w = load()
with open(f'{ROOT}/calls', 'a') as calls:
    calls.write(json.dumps([CMD, *ARGS]) + '\n')
fcntl.flock(_lock, fcntl.LOCK_UN)


def lvs():
    rows = [{'vg_name': vg, 'lv_name': 'data', 'lv_uuid': 'P' + vg, 'lv_size': str(p['size']), 'data_percent': str(p['data']),
             'metadata_percent': str(p['meta']), 'lv_metadata_size': str(p['size'] // 100)} for vg, p in w['pools'].items()]
    for name, size in w['lvs'].items():
        vg, lv = name.split('/')
        rows.append({'vg_name': vg, 'lv_name': lv, 'lv_uuid': 'U' + name, 'lv_size': str(size), 'data_percent': '1',
                     'metadata_percent': '', 'lv_metadata_size': ''})
    done(json.dumps({'report': [{'lv': rows}]}))


def pvesm():
    if ARGS[0] == 'status':
        done('Name Type Status Total Used Available %\n'
             + ''.join(f'{n} lvmthin {s} 1 1 1 1%\n' for n, s in w['storages'].items()))
    if ARGS[0] == 'list':
        vmid = option('--vmid')
        done('Volid Format Type Size VMID\n'
             + ''.join(f'{ARGS[1]}:{x.split("/")[1]} raw images 1 {vmid}\n' for x in w['lvs']
                       if VG.get(ARGS[1]) == x.split('/')[0] and f'-{vmid}-' in x))
    if ARGS[0] == 'extractconfig':
        done(w['archives'][ARGS[1].split('/')[-1]])


def systemctl():
    if ARGS[0] == 'show':
        if w.get('systemctl_silent'):
            done(code=1)
        states = w.get('services', {}) if time.time() < w.get('services_until', 9e12) else {}
        done('\n'.join(f'Id={u}\nLoadState={"loaded" if states.get(u, 1) else "not-found"}\n'
                       f'ActiveState={states.get(u, "inactive") or "inactive"}\n' for u in ARGS[3:]))
    done(json.dumps(w.get('timers', [])))


def e2fsck():
    if '-y' in ARGS:                    # allowed on the overlay only, never on the disk itself
        if '/mapper/restore-test-99' not in ARGS[-1] or not w.get('dm'):
            forbidden('e2fsck writes to a disk')
        if w.get('overlay_full'):
            x = load()
            x['dm_broken'] = 1
            store(x)
        done(w.get('e2fsck_y', 'Pass 1: Checking inodes, blocks, and sizes\n'), w.get('e2fsck_y_code', 0))
    done(code=w.get('e2fsck_after' if 'mapper' in ARGS[-1] else 'e2fsck', 0))


def dmsetup():
    if ARGS[0] == 'ls':
        done(''.join(f'{n}\t(253:9)\n' for n in w.get('dm', {})) or 'No devices found\n')
    if ARGS[0] == 'status':
        done('0 8 snapshot ' + ('Invalid' if w.get('dm_broken') else '24/131072 0') + '\n')
    x = load()
    if ARGS[0] == 'create':
        table = ARGS[3].split()
        assert table[2] == 'snapshot' and table[5] == 'N'
        assert '-disk-' in x['all_loops'][table[3]] and x['loops'][table[4]].endswith('/overlay')
        x.setdefault('dm', {})[ARGS[1]] = 1
    else:
        del x['dm'][ARGS[-1]]
    store(x)


def losetup():
    x = load()
    if '--list' in ARGS:
        if x.get('release_at') and time.time() > x['release_at']:
            x.update(loops={}, release_at=0)
            store(x)
        done(''.join(f'{n} {d}\n' for n, d in x['loops'].items()))
    if ARGS[0] == '-d':
        if x.get('dm'):
            forbidden('loop device released before the overlay')
        if x.get('slow_loop'):
            x['release_at'] = time.time() + 0.1
        else:
            del x['loops'][ARGS[1]]
        store(x)
        done()
    if '--read-only' not in ARGS and not ARGS[-1].endswith('/overlay'):
        forbidden('disk attached writable')
    name = f'{ROOT}/dev/loop{len(x["loops"])}'
    x['loops'][name] = os.path.realpath(ARGS[-1])
    x.setdefault('all_loops', {})[name] = ARGS[-1]
    store(x)
    done(name + '\n')


def mount():
    if w.get('mount_fails'):
        done(code=32)
    if 'ro' not in option('-o').split(','):
        forbidden('writable mount')
    x = load()
    x['mounts'][ARGS[-1]] = 1
    store(x)
    os.rmdir(ARGS[-1])
    os.symlink(f'{ROOT}/content', ARGS[-1])


def umount():
    x = load()
    del x['mounts'][ARGS[0]]
    store(x)
    os.unlink(ARGS[0])
    os.mkdir(ARGS[0])


def qm_create(vmid):
    assert not os.path.exists(conf(vmid))
    archive, storage = w['archives'][option('--archive').split('/')[-1]], option('--storage')
    vg, created = VG[storage], []
    with open(conf(vmid), 'w') as f:
        f.write('memory: 128\nlock: create\n')

    def undo(*_):
        x = load()
        for n in created:
            x['lvs'].pop(n, None)
        store(x)
        if os.path.exists(conf(vmid)):
            os.unlink(conf(vmid))
        sys.exit(1)

    signal.signal(signal.SIGTERM, undo)
    result = {}
    for line in archive.splitlines():
        if line.startswith('#'):
            continue
        key, value = line.split(': ', 1)
        if re.match(r'(efidisk|scsi|virtio|ide|sata)\d', key) and 'cdrom' not in value:
            if 'backup=0' in value:
                continue
            lv = f'vm-{vmid}-disk-{len(created)}'
            created.append(f'{vg}/{lv}')
            x = load()
            x['lvs'][f'{vg}/{lv}'] = 7
            x['pools'][vg]['data'] += w.get('restore_fills', 5)
            store(x)
            os.makedirs(f'{ROOT}/dev/{vg}', exist_ok=True)         # like LVM: /dev/<vg>/<lv> points to /dev/dm-N
            node = f'{ROOT}/dev/dm-{len(x["lvs"])}'
            open(node, 'w').close()
            if not os.path.lexists(f'{ROOT}/dev/{vg}/{lv}'):
                os.symlink(node, f'{ROOT}/dev/{vg}/{lv}')
            value = f'{storage}:{lv},' + value.split(',', 1)[1]
        result[key] = value
    time.sleep(w.get('restore_s', 0))
    if w.get('power_failure'):
        os.kill(os.getppid(), signal.SIGKILL)
        time.sleep(0.2)
        done(code=1)
    if w.get('restore_fails'):
        undo()
    for i in range(2, len(ARGS), 2):
        if ARGS[i] not in ('--archive', '--storage', '--unique', '--bwlimit'):
            result[ARGS[i][2:]] = ARGS[i + 1]
    result.update(w.get('after_restore', {}))
    description = result.pop('description')
    with open(conf(vmid), 'w') as f:
        f.write(f'#{description}\n' + ''.join(f'{k}: {v}\n' for k, v in result.items()))
    x = load()
    x['status'][vmid] = 'stopped'
    store(x)
    if w.get('real_guest_changes'):
        with open(conf(302), 'a') as f:
            f.write('cores: 3\n')


def qm():
    verb = ARGS[0]
    if verb == 'list':
        done('VMID NAME STATUS MEM(MB) BOOTDISK(GB) PID\n' + ''.join(f'{v} n {s} 1 1 1\n' for v, s in w['status'].items()))
    vmid = ARGS[2] if verb == 'guest' else ARGS[1]
    if verb == 'status':
        done(f'status: {w["status"][vmid]}\n')
    if verb == 'agent':
        done(code=0 if w.get('agent', 1) else 1)
    if verb == 'guest':
        sys.stdin.read()
        answer = w['copy'] if vmid.startswith('99') else w['live']
        done(json.dumps({'out-data': ''.join(f'{k}={v}\n' for k, v in answer.items()) + ('' if w.get('no_end') else 'end=1\n')}))
    # ---- modifying from here on: never outside the test IDs
    if not re.fullmatch('994[0-9]', vmid):
        forbidden(' '.join(ARGS))
        done(code=9)
    if verb == 'create':
        qm_create(vmid)
    if verb == 'set' and not w.get('set_has_no_effect'):
        with open(conf(vmid)) as f:
            lines = f.read().splitlines()
        if ARGS[2] == '--delete':
            lines = [x for x in lines if x.split(':')[0] not in ARGS[3].split(',')]
        else:
            lines = [f'{ARGS[2][2:]}: {ARGS[3]}' if x.startswith(ARGS[2][2:] + ':') else x for x in lines]
        with open(conf(vmid), 'w') as f:
            f.write('\n'.join(lines) + '\n')
    if verb in ('start', 'stop'):
        x = load()
        x['status'][vmid] = 'running' if verb == 'start' or x.get('stop_has_no_effect') else 'stopped'
        store(x)
        time.sleep(w.get('start_s', 0) if verb == 'start' else 0)
    if verb == 'destroy':
        x = load()
        in_use = [d for d in x['loops'].values() if '/vm-3' not in d]    # disks of real guests may be in use
        if in_use or x.get('dm') or x['mounts'] or x['status'][vmid] != 'stopped':
            forbidden('destroy while the copy is in use')
        x['status'].pop(vmid)
        x['lvs'] = {n: s for n, s in x['lvs'].items() if f'/vm-{vmid}-' not in n}
        store(x)
        os.unlink(conf(vmid))


def dumpe2fs():
    done(w.get('dumpe2fs', 'Filesystem features: has_journal\nFilesystem state:         clean\n'))


def lvchange():
    done()


globals()[CMD]()
