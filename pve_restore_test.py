#!/usr/bin/env python3
"""pve-restore-test: prove that your Proxmox VE backups can be restored, without risking the originals.

Restores the newest vzdump archive of one VM as a disposable copy, checks the filesystems and files on its disks,
boots it with the network unplugged if there is enough memory, and removes the copy again.

Safety rules, in order of importance:
  - Backups are only ever read.
  - The only guest that is ever modified is the copy, inside a reserved ID range. Every modifying command goes
    through modify(), which checks the ID, the source, a list of forbidden options and the copy's unique marker.
  - The copy is removed only if may_remove() recognises every part of it. When in doubt it is left alone and reported.
"""
import argparse
import contextlib
import dataclasses
import datetime
import fcntl
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import signal
import sqlite3
import stat
import struct
import subprocess
import sys
import time
import tomllib

VERSION = '0.1.0'

# ---------------------------------------------------------------- paths and fixed limits
CONFIG_FILE = '/etc/pve-restore-test/config.toml'
ENABLED_FILE = '/etc/pve-restore-test/enabled'
STATE_DIR = '/var/lib/pve-restore-test'
RUN_DIR = '/run/pve-restore-test'
PVE = '/etc/pve'
PROC = '/proc'
DEV = '/dev'
QEMU_PID = '/run/qemu-server/%d.pid'

ARCHIVE_MIN_AGE = 3600              # younger archives may still be in the process of being written or copied
CLEANUP_RESERVE = 30 * 60           # kept free before a blackout time: abort restore 10 min, stop 4 min, destroy 15 min
RESTORE_ABORT_TIME = 600            # how long an aborted restore may clean up after itself
SERVICES_TIME = 8 * 60
CHECKS_TIME = 14 * 60               # estimate for everything after the restore, without booting
REBOOT_DISTANCE = 3 * 3600
HOST_MEMORY_EMERGENCY_MB = 700      # stop the copy at once if the host has less than this available
HOST_SWAP_GROWTH_MB = 512           # ... or if it swaps out this much more than before the copy was started
OVERLAY_SIZE = 4 * 2**30            # upper limit for changes e2fsck may make on top of the read-only disk
DISK_HEADROOM = 5 * 10**9           # never fill the host's root filesystem closer than this
TICK = 5

MARKER = re.compile(r'RT-\d{14}-[0-9a-f]{16}')
TAG = 'restore-test'
# Only these keys may remain in the copy's configuration. Everything else (PCI/USB passthrough, serial ports, hook
# scripts, raw QEMU arguments, start order, ...) is removed before the copy can be started.
ALLOWED_KEYS = re.compile(
    r'(acpi|agent|balloon|bios|boot|cores|cpu|cpulimit|cpuunits|description|kvm|localtime|machine|memory|meta|name'
    r'|numa|onboot|ostype|scsihw|smbios1|sockets|tablet|tags|vga|vmgenid'
    r'|net\d+|efidisk0|tpmstate0|(ide|sata|scsi|virtio)\d+)'
)
DISK_KEY = re.compile(r'(efidisk|tpmstate|ide|sata|scsi|virtio)\d+')
ARCHIVE_NAME = r'vzdump-qemu-%d-\d{4}_\d\d_\d\d-\d\d_\d\d_\d\d\.vma(\.zst|\.gz|\.lzo)?'


class Skipped(Exception):
    """The situation does not allow a test right now. guest=True: the reason is this guest, try another one next time."""

    def __init__(self, text, guest=False):
        super().__init__(text)
        self.guest = guest


class Failed(Exception):
    """The test failed, or a safety rule was violated."""


class TimeUp(Failed):
    """The run's time is over. That says nothing about the backup, so the run counts as skipped if cleanup works."""


class Interrupted(Exception):
    """Stopped from outside (systemctl stop, Ctrl-C, shutdown)."""


# ---------------------------------------------------------------- configuration
@dataclasses.dataclass
class Guest:
    vmid: int
    expect: list = dataclasses.field(default_factory=list)
    min_filesystems: int = 1
    check: str = ''
    compare_with_live: bool = False


@dataclasses.dataclass
class Config:
    backup_storage: str = ''
    target_storages: list = dataclasses.field(default_factory=list)
    test_ids: list = dataclasses.field(default_factory=lambda: [9940, 9949])
    bridge: str = 'vmbr0'
    copy_memory_mb: int = 1536
    host_reserve_mb: int = 1024
    max_pool_percent: float = 80.0
    restore_limit_mib_s: int = 120
    restore_speed_mb_s: int = 60
    max_runtime_minutes: int = 90
    boot_timeout_minutes: float = 10
    max_wait_minutes: int = 60
    max_backup_age_days: float = 3
    max_days_without_success: float = 63
    max_days_without_full_test: float = 182
    blackout_times: list = dataclasses.field(default_factory=list)
    wait_for_services: list = dataclasses.field(default_factory=list)
    avoid_timers: list = dataclasses.field(default_factory=list)
    count_tolerance_percent: float = 20
    guests: dict = dataclasses.field(default_factory=dict)      # {101: Guest}, in the order of the file

    def ids(self):
        return range(self.test_ids[0], self.test_ids[1] + 1)


cfg = Config()


def _typed(cls, values, where):
    """Build a dataclass from a TOML table. Unknown keys and wrong types are errors, not surprises at 3 am."""
    fields = {f.name: f for f in dataclasses.fields(cls)}
    for key, value in values.items():
        if key not in fields:
            raise ValueError(f'{where}: unknown setting "{key}"')
        want = fields[key].type
        fits = isinstance(value, (int, float) if want is float else want) and isinstance(value, bool) == (want is bool)
        if not fits:
            raise ValueError(f'{where}: "{key}" must be of type {want.__name__}')
    return cls(**values)


def load_config(path):
    with open(path, 'rb') as f:
        raw = tomllib.load(f)
    tables = raw.pop('guests', {})
    if not isinstance(tables, dict) or not all(isinstance(t, dict) for t in tables.values()):
        raise ValueError('guests must be tables such as [guests.101]')
    c = _typed(Config, raw, 'config')
    for vmid, table in tables.items():
        if not re.fullmatch(r'[1-9]\d{2,8}', vmid):
            raise ValueError(f'guests: "{vmid}" is not a VM ID')
        if 'vmid' in table:
            raise ValueError(f'guests.{vmid}: unknown setting "vmid"')
        c.guests[int(vmid)] = _typed(Guest, dict(table, vmid=int(vmid)), f'guests.{vmid}')
    check_config(c)
    return c


def check_config(c):
    def need(condition, text):
        if not condition:
            raise ValueError(text)

    storage_id = re.compile(r'[A-Za-z][A-Za-z0-9._-]*')
    strings = ('target_storages', 'blackout_times', 'wait_for_services', 'avoid_timers')
    for name in strings:
        need(all(isinstance(x, str) for x in getattr(c, name)), f'{name} must contain strings')
    need(storage_id.fullmatch(c.backup_storage), 'backup_storage is missing or invalid')
    need(c.target_storages, 'target_storages is missing')
    need(all(storage_id.fullmatch(s) for s in c.target_storages), 'target_storages contains an invalid name')
    need(len(c.test_ids) == 2 and all(type(i) is int for i in c.test_ids), 'test_ids must be [first, last]')
    need(100 <= c.test_ids[0] <= c.test_ids[1] <= 999999999, 'test_ids is not a valid range')
    need(c.test_ids[1] - c.test_ids[0] < 20, 'test_ids must not cover more than 20 IDs')
    need(re.fullmatch(r'[A-Za-z][A-Za-z0-9_.-]*', c.bridge), 'bridge is invalid')
    need(c.guests, 'no guests configured')
    need(c.copy_memory_mb >= 256, 'copy_memory_mb must be at least 256')
    need(c.host_reserve_mb >= HOST_MEMORY_EMERGENCY_MB, f'host_reserve_mb must be at least {HOST_MEMORY_EMERGENCY_MB}')
    need(0 < c.max_pool_percent <= 95, 'max_pool_percent must be between 0 and 95')
    for name in ('restore_limit_mib_s', 'restore_speed_mb_s', 'boot_timeout_minutes', 'max_backup_age_days',
                 'max_days_without_success', 'max_days_without_full_test'):
        need(getattr(c, name) > 0, f'{name} must be positive')
    need(c.max_runtime_minutes > c.boot_timeout_minutes + CHECKS_TIME / 60,
         f'max_runtime_minutes must be more than boot_timeout_minutes + {CHECKS_TIME // 60}')
    need(c.max_wait_minutes >= 0 and c.count_tolerance_percent >= 0, 'negative value')
    for t in c.blackout_times:
        need(re.fullmatch(r'([01]\d|2[0-3]):[0-5]\d', t), f'blackout_times: "{t}" is not HH:MM')
    for name, kind in (('wait_for_services', 'service'), ('avoid_timers', 'timer')):
        for u in getattr(c, name):
            need(re.fullmatch(rf'[A-Za-z0-9@_][A-Za-z0-9@_.:\\-]*\.{kind}', u), f'{name}: "{u}" is not a .{kind} unit')
    for g in c.guests.values():
        need(g.vmid not in c.ids(), f'guest {g.vmid} lies inside test_ids')
        need(g.min_filesystems >= 0, f'guests.{g.vmid}: min_filesystems is negative')
        for x in g.expect:
            m = re.fullmatch(r'(file|dir|sqlite):/?([^/].*)', x) if isinstance(x, str) else None
            need(m and '..' not in m[2].split('/'), f'guests.{g.vmid}: expect "{x}" must look like file:etc/fstab')
        need(not g.check or g.check.startswith('/'), f'guests.{g.vmid}: check must be an absolute path')


# ---------------------------------------------------------------- helpers
class State:
    def __init__(self):
        self.deadline = None        # monotonic time at which testing must end
        self.cleaning = False       # during cleanup neither the deadline nor a signal interrupts anything
        self.signal = 0
        self.started = None         # marker of the copy that THIS run has started
        self.swap_before = 0


state = State()


def log(text):
    print(text, flush=True)


def on_signal(number, _frame):
    state.signal = number           # only remembered here, evaluated in safe places by check_interrupt()


def check_interrupt():
    if state.signal and not state.cleaning:
        raise Interrupted(f'stopped by signal {state.signal}')


@contextlib.contextmanager
def cleanup_mode():
    before, state.cleaning = state.cleaning, True
    try:
        yield
    finally:
        state.cleaning = before


def time_left(at_most):
    check_interrupt()
    if state.deadline is None or state.cleaning:
        return at_most
    left = state.deadline - time.monotonic()
    if left < 1:
        raise TimeUp('time was up before the test finished')
    return min(at_most, left)


def run(cmd, timeout=60, stdin=None, check=True, output=None, watch=None, grace=10, kill=True):
    """Run a command without a shell and return (exit code, stdout).

    On timeout or interruption the command gets exactly one TERM (qm then cleans up by itself) and `grace` seconds.
    kill=False: afterwards it is NOT killed but reported, because a killed restore could leave debris behind."""
    env = dict(os.environ, LC_ALL='C.UTF-8', LVM_SUPPRESS_FD_WARNINGS='1')
    begin = time.monotonic()
    end = begin + time_left(timeout)
    out_file = open(output, 'xb') if output else subprocess.PIPE
    try:
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL, stdout=out_file,
                             stderr=subprocess.STDOUT if output else subprocess.PIPE, env=env, start_new_session=True)
    except OSError as e:
        raise Failed(f'{cmd[0]} cannot be run: {e.strerror}') from None
    finally:
        if output:
            out_file.close()
    name = ' '.join(cmd[:2])
    out = err = b''
    try:
        while True:
            try:
                out, err = p.communicate(stdin, timeout=max(0.1, min(TICK, end - time.monotonic())))
                break
            except subprocess.TimeoutExpired:
                stdin = None
                if time.monotonic() >= end:
                    time_left(1)    # raises TimeUp if the whole run is over, not only this command's limit
                    raise Failed(f'time limit reached: {name}') from None
                check_interrupt()
                if watch:
                    watch()
    except BaseException:
        if p.poll() is None:
            if not kill:            # right after its start qm does not react to TERM yet
                time.sleep(max(0, 3 - (time.monotonic() - begin)))
            p.terminate()
            try:
                p.communicate(timeout=grace)
            except subprocess.TimeoutExpired:
                if kill:
                    p.kill()
                    try:
                        p.communicate(timeout=30)
                    except subprocess.TimeoutExpired:
                        log(f'WARNING: {name} hangs in the kernel (storage gone?), not waiting any longer')
                else:
                    log(f'WARNING: {name} does not terminate and keeps running')
        raise
    if check and p.returncode:
        lines = (err or b'').decode('utf-8', 'replace').strip().splitlines()
        raise Failed(f'{name} failed (exit code {p.returncode}) {lines[-1][:160] if lines else ""}'.rstrip())
    return p.returncode, (out or b'').decode('utf-8', 'replace')


def read(path, default=None):
    try:
        with open(path, encoding='utf-8', errors='replace') as f:
            return f.read()
    except OSError:
        if default is None:
            raise
        return default


def write(path, text):
    """Replace a file atomically."""
    with open(f'{path}.new', 'w') as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f'{path}.new', path)


def read_json(path, default):
    try:
        return json.loads(read(path))
    except (OSError, ValueError):
        return default


def is_test_id(vmid):
    """Strict on purpose: '09940', '9940\\n' or '9940;rm' are not test IDs."""
    return re.fullmatch(r'[1-9][0-9]{2,8}', str(vmid)) is not None and int(vmid) in cfg.ids()


def require_test_id(vmid):
    if not is_test_id(vmid):
        raise Failed(f'SAFETY: target ID is not within {cfg.test_ids[0]}-{cfg.test_ids[1]}')


# ---------------------------------------------------------------- Proxmox configuration files
def conf_path(vmid):
    return f'{PVE}/qemu-server/{int(vmid)}.conf'


def parse_conf(text):
    """Main section of a guest configuration as a dict. Comment lines form the description.
    '_sections': there are [snapshot] parts. '_unreadable': there are lines this parser does not understand."""
    conf, description = {'_sections': False}, []
    for line in text.splitlines():
        if line.startswith('['):
            conf['_sections'] = True
            break
        if line.startswith('#'):
            description.append(line[1:])
            continue
        m = re.fullmatch(r'([a-z][a-z_-]*\d*):\s*(.*?)\s*', line)
        if m:
            conf[m[1]] = m[2]
        elif line.strip():
            conf['_unreadable'] = True
    if description:
        conf['description'] = '\n'.join(description)
    return conf


def copy_conf(target):
    return parse_conf(read(conf_path(target)))


def split_value(value):
    """'store:vol,a=1,b=2' -> ('store:vol', {'a': '1', 'b': '2'})"""
    parts = value.split(',')
    options = dict(p.split('=', 1) for p in parts if '=' in p)
    return ('' if '=' in parts[0] else parts[0]) or options.get('file', ''), options


def parse_size(text):
    m = re.fullmatch(r'(\d+(?:\.\d+)?)([KMGT]?)', text or '')
    if not m:
        raise Failed('disk size is unreadable')
    return int(float(m[1]) * 1024 ** ' KMGT'.index(m[2] or ' '))


def is_cdrom(value):
    return split_value(value)[1].get('media') == 'cdrom'


def storages():
    """/etc/pve/storage.cfg as {'local-lvm': {'type': 'lvmthin', 'vgname': 'pve', ...}}"""
    result, current = {}, None
    for line in read(f'{PVE}/storage.cfg').splitlines():
        if line[:1].isspace():
            key, _, value = line.strip().partition(' ')
            if key and current is not None:
                current[key] = value.strip()
        elif line.strip():          # never add the lines of a section we do not understand to the one before it
            m = re.fullmatch(r'(\S+):\s*(\S+)\s*', line)
            current = {'type': m[1].lower()} if m else None
            if m:
                result[m[2]] = current
    return result


def thin_pools():
    """[(storage, volume group, thin pool)] for target_storages, in the configured order"""
    known, result = storages(), []
    for name in cfg.target_storages:
        s = known.get(name)
        if not s:
            raise Failed(f'target storage {name} does not exist')
        if s['type'] != 'lvmthin' or not s.get('vgname') or not s.get('thinpool'):
            raise Failed(f'target storage {name} is of type {s["type"]}, only lvmthin is supported')
        result.append((name, s['vgname'], s['thinpool']))
    return result


def dump_dir():
    s = storages().get(cfg.backup_storage)
    if not s:
        raise Failed(f'backup storage {cfg.backup_storage} does not exist')
    if s['type'] == 'pbs':
        raise Failed(f'backup storage {cfg.backup_storage} is a Proxmox Backup Server, only vzdump files are supported')
    base = s.get('path') or f'/mnt/pve/{cfg.backup_storage}'
    m = re.search(r'(?:^|,)backup=([^,]+)', s.get('content-dirs', ''))
    return f'{base}/{m[1].strip("/") if m else "dump"}'


def other_confs():
    """Configurations of all guests in the cluster except test IDs: {'node/qemu-server/101': text}"""
    result = {}
    for node in sorted(os.listdir(f'{PVE}/nodes')):
        for kind in ('qemu-server', 'lxc'):
            d = f'{PVE}/nodes/{node}/{kind}'
            for f in sorted(os.listdir(d)) if os.path.isdir(d) else []:
                if f.endswith('.conf') and not is_test_id(f[:-5]):
                    result[f'{node}/{kind}/{f[:-5]}'] = read(f'{d}/{f}')
    return result


# ---------------------------------------------------------------- is this a good moment? (read only)
def running_jobs():
    """Names of running jobs that must not overlap with a test."""
    found = set()
    for pid in os.listdir(PROC):
        if not pid.isdigit() or int(pid) == os.getpid():
            continue
        try:
            with open(f'{PROC}/{pid}/cmdline', 'rb') as f:
                args = [a for a in f.read().decode('utf-8', 'replace').split('\0') if a]
        except OSError:
            continue
        if not args:
            continue
        m = re.match(r'task UPID:[^:]*:[^:]*:[^:]*:[^:]*:([a-z]+)', args[0])
        if m and m[1] not in ('vncproxy', 'vncshell', 'termproxy', 'spiceproxy'):
            found.add(f'task {m[1]}')
        names = {os.path.basename(x) for x in args[0].split()[:1] + args[1:3]}      # also 'perl /usr/sbin/qmrestore'
        found |= names & {'vzdump', 'qmrestore', 'vma', 'pct', 'qmigrate', 'pvesr'}
        if 'qm' in names and set(args) & {'create', 'clone', 'migrate', 'importdisk', 'import', 'move-disk', 'move_disk',
                                          'disk', 'destroy', 'remote-migrate', 'restore'}:
            found.add('qm')
    return found


def busy_services():
    """Units from wait_for_services that are not certainly at rest. A running oneshot service is 'activating'.
    A missing unit or answer counts as unclear, and then nothing is started."""
    if not cfg.wait_for_services:
        return set()
    try:
        _, text = run(['systemctl', 'show', '-p', 'Id,LoadState,ActiveState', *cfg.wait_for_services], check=False)
    except TimeUp:
        raise
    except Failed:
        text = ''
    units = {}
    for block in text.split('\n\n'):
        d = dict(x.split('=', 1) for x in block.splitlines() if '=' in x)
        units[d.get('Id')] = d
    busy = set()
    for name in cfg.wait_for_services:
        u = units.get(name, {})
        if u.get('LoadState') != 'loaded' or not u.get('ActiveState'):
            busy.add(f'{name} (state unclear)')
        elif u['ActiveState'] not in ('inactive', 'failed'):
            busy.add(name)
    return busy


def seconds_to_blackout(now=None):
    """Seconds until testing has to end because of the next blackout time (local time)."""
    now = now or time.time()
    today = datetime.datetime.fromtimestamp(now).date()
    waits = []
    for day in (0, 1):
        for t in cfg.blackout_times:
            at = datetime.datetime.combine(today + datetime.timedelta(day), datetime.time.fromisoformat(t)).timestamp()
            if at > now:
                waits.append(at - now)
    return min(waits) - CLEANUP_RESERVE if waits else math.inf


def obstacles(now=None):
    """(hard, waitable) reasons not to test now. Waitable: a service from wait_for_services is still running."""
    now = now or time.time()
    hard = []
    window = cfg.max_runtime_minutes * 60 + CLEANUP_RESERVE
    if os.path.exists('/run/systemd/shutdown/scheduled'):
        hard.append('a shutdown is scheduled')
    try:
        timers = json.loads(run(['systemctl', 'list-timers', '--all', '--output=json', '--no-pager'])[1] or '[]')
    except TimeUp:
        raise
    except (Failed, ValueError):
        timers = []
        hard.append('timers are unreadable')
    for t in timers:
        unit, at = t.get('unit') or '', (t.get('next') or 0) / 1e6
        if re.search(r'reboot|shutdown', unit) and now <= at <= now + REBOOT_DISTANCE:
            hard.append(f'{unit} is due soon')
        elif unit in cfg.avoid_timers and now <= at <= now + window:
            hard.append(f'{unit} is due soon')
    for name, text in other_confs().items():
        if parse_conf(text).get('lock'):
            hard.append(f'guest {name} is locked')
    jobs = running_jobs()
    if jobs:
        hard.append('currently running: ' + ', '.join(sorted(jobs)))
    services = busy_services()
    return hard, ['currently running: ' + ', '.join(sorted(services))] if services else []


def wait_for_good_moment():
    """Wait for other services for a limited time and re-check ALL reasons in every round.
    Returns the reasons why the run has to be skipped (empty: go ahead)."""
    end = min(time.monotonic() + cfg.max_wait_minutes * 60, state.deadline - time_after_restore())
    announced = None
    while True:
        try:
            check_interrupt()
            hard, waitable = obstacles()
        except Interrupted:
            return ['stopped while waiting']
        if hard or not waitable or time.monotonic() >= end:
            return hard + waitable
        if waitable != announced:
            log(f'Waiting, {waitable[0]}')
            announced = waitable
        time.sleep(min(TICK * 3, max(0, end - time.monotonic())))


# ---------------------------------------------------------------- storage, memory, free ID (read only)
def lvs():
    _, text = run(['lvs', '-a', '--reportformat', 'json', '--units', 'b', '--nosuffix', '-o',
                   'vg_name,lv_name,lv_uuid,lv_size,data_percent,metadata_percent,lv_metadata_size'])
    try:
        volumes = json.loads(text)['report'][0]['lv']
    except (ValueError, KeyError, IndexError):
        volumes = []
    if not volumes:
        raise Failed('lvs returned nothing')
    return volumes


def volumes_of(vmid):
    """Every volume whose name contains this ID as a separate number, in any volume group."""
    pattern = re.compile(rf'(^|[^0-9]){int(vmid)}([^0-9]|$)')
    return [f"{v['vg_name']}/{v['lv_name']}" for v in lvs() if pattern.search(v['lv_name'])]


def pool_usage():
    volumes = {(v['vg_name'], v['lv_name']): v for v in lvs()}
    result = {}
    for storage, vg, pool in thin_pools():
        v = volumes.get((vg, pool))
        if v:
            result[storage] = {'size': int(v['lv_size']), 'data': float(v['data_percent']),
                               'meta': float(v['metadata_percent']), 'meta_size': int(v['lv_metadata_size'])}
    return result


def usage_after(pool, size):
    """Usage in % if the copy's disks were written COMPLETELY (metadata: 64 bytes per 64 KiB block)."""
    return pool['data'] + 100 * size / pool['size'], pool['meta'] + 100 * (size / 65536 * 64) / pool['meta_size']


def too_full(pool):
    return pool['data'] > cfg.max_pool_percent or pool['meta'] > cfg.max_pool_percent


def storage_status():
    """[(name, status)] of all storages that hold disk images"""
    _, text = run(['pvesm', 'status', '--content', 'images'])
    return [(x[0], x[2]) for x in map(str.split, text.splitlines()[1:]) if len(x) > 2]


def choose_storage(size):
    active = {name for name, status in storage_status() if status == 'active'}
    usage, reasons = pool_usage(), []
    for name in cfg.target_storages:
        if name not in active or name not in usage:
            reasons.append(f'{name} is not active')
            continue
        data, meta = usage_after(usage[name], size)
        if data <= cfg.max_pool_percent and meta <= cfg.max_pool_percent:
            return name, round(data, 1), round(meta, 1)
        reasons.append(f'{name} could fill up to {max(data, meta):.0f} %')
    raise Skipped('not enough space: ' + '; '.join(reasons), guest=True)


def memory_available_mb():
    return int(re.search(r'^MemAvailable:\s+(\d+)', read(f'{PROC}/meminfo'), re.M)[1]) // 1024


def swap_used_mb():
    v = {m[1]: int(m[2]) for m in re.finditer(r'^Swap(Total|Free):\s+(\d+)', read(f'{PROC}/meminfo'), re.M)}
    return (v['Total'] - v['Free']) // 1024


def guard_memory():
    if memory_available_mb() < HOST_MEMORY_EMERGENCY_MB:
        raise Skipped('emergency stop, the host is running out of memory')
    if swap_used_mb() - state.swap_before > HOST_SWAP_GROWTH_MB:
        raise Skipped('emergency stop, the host is swapping')


def id_is_free(vmid):
    """No configuration, firewall file, cluster entry, logical volume or image on any storage uses this ID."""
    if not is_test_id(vmid):
        return False
    for root in [PVE] + [f'{PVE}/nodes/{n}' for n in os.listdir(f'{PVE}/nodes')]:
        if any(os.path.lexists(f'{root}/{kind}/{vmid}.conf') for kind in ('qemu-server', 'lxc')):
            return False
    if os.path.lexists(f'{PVE}/firewall/{vmid}.fw') or re.search(rf'"{vmid}"\s*:', read(f'{PVE}/.vmlist')):
        return False
    if volumes_of(vmid):
        return False
    for name, status in storage_status():
        if status == 'disabled':
            continue
        if status != 'active':
            raise Skipped(f'storage {name} is unreachable, cannot make sure that an ID is free')
        _, text = run(['pvesm', 'list', name, '--content', 'images', '--vmid', str(vmid)])
        if any(line.strip() for line in text.splitlines()[1:]):
            return False
    return True


def free_id():
    for vmid in cfg.ids():
        if id_is_free(vmid):
            return vmid
    raise Skipped(f'no free test ID in {cfg.test_ids[0]}-{cfg.test_ids[1]}')


# ---------------------------------------------------------------- backups (read only)
def newest_archive(vmid, now=None):
    now, folder = now or time.time(), dump_dir()
    pattern = re.compile(ARCHIVE_NAME % int(vmid))
    try:
        names = sorted(f for f in os.listdir(folder) if pattern.fullmatch(f))
    except OSError:
        raise Failed(f'backup folder of {cfg.backup_storage} is unreadable') from None
    if not names:
        raise Failed(f'no backup of {vmid} found')
    st = os.stat(f'{folder}/{names[-1]}')
    age = now - st.st_mtime
    if age < ARCHIVE_MIN_AGE:
        raise Skipped(f'newest backup of {vmid} is less than an hour old')
    if age > cfg.max_backup_age_days * 86400:
        raise Failed(f'newest backup of {vmid} is {age / 86400:.0f} days old')
    if st.st_size < 1000:
        raise Failed(f'newest backup of {vmid} is empty')
    return {'file': names[-1], 'volid': f'{cfg.backup_storage}:backup/{names[-1]}', 'bytes': st.st_size}


def archive_conf(volid):
    _, text = run(['pvesm', 'extractconfig', volid], timeout=120)
    conf = parse_conf(text)
    conf['_saved'] = re.findall(r'^#qmdump#map:([a-z]+\d+):', text, re.M)
    return conf


def make_plan(conf):
    """What will be restored according to the configuration inside the archive. Anything unusual means: no restore."""
    if conf.get('_unreadable') or conf.get('template') or not conf['_saved']:
        raise Skipped('unusual configuration in the archive', guest=True)
    disks, not_saved = {}, []
    for key, value in conf.items():
        if key.startswith('_') or not DISK_KEY.fullmatch(key):
            continue
        volume, options = split_value(value)
        if is_cdrom(value):
            if 'cloudinit' in value:
                raise Skipped('guests with a cloud-init drive are not supported yet', guest=True)
        elif options.get('backup') in ('0', 'no', 'off', 'false'):
            if key in conf['_saved']:
                raise Skipped(f'{key}: the archive contradicts itself', guest=True)
            not_saved.append(key)
        elif volume.startswith('/') or ':' not in volume:
            raise Skipped(f'{key} is passed through', guest=True)
        elif key not in conf['_saved']:
            raise Skipped(f'{key} is configured but not part of the archive', guest=True)
        else:
            disks[key] = parse_size(options.get('size'))
    if set(conf['_saved']) != set(disks):
        raise Skipped('the disks in the archive do not match its configuration', guest=True)
    return {'disks': disks, 'bytes': sum(disks.values()), 'not_saved': not_saved,
            'removed': sorted(k for k in conf if not k.startswith('_') and not ALLOWED_KEYS.fullmatch(k)),
            'nets': sorted(k for k in conf if re.fullmatch(r'net\d+', k))}


def time_after_restore():
    return CHECKS_TIME + cfg.boot_timeout_minutes * 60


def time_needed(archive):
    return archive['bytes'] / (cfg.restore_speed_mb_s * 1e6) + time_after_restore()


# ---------------------------------------------------------------- modifying: ONLY our own copy
def marker_in(conf):
    m = re.findall(r'restore-test-marker (\S+)', conf.get('description', ''))
    return m[0] if len(m) == 1 and MARKER.fullmatch(m[0]) else None


def not_our_copy(target, marker):
    """Reasons why <target> is NOT beyond doubt our copy (empty: it is)."""
    if not is_test_id(target):
        return ['not a test ID']
    if not MARKER.fullmatch(marker or ''):
        return ['invalid marker']
    try:
        conf = copy_conf(target)
    except OSError:
        return ['no configuration']
    reasons = []
    if TAG not in re.split(r'[;, ]', conf.get('tags', '')):
        reasons.append('tag is missing')
    if marker_in(conf) != marker:
        reasons.append('marker does not match')
    if not re.fullmatch(r'restore-test-\d+', conf.get('name', '')):
        reasons.append('name does not match')
    return reasons


def may_remove(target, marker):
    """Strictest check, before removal: it is our copy AND every disk belongs to it. Returns reasons against (empty: ok)."""
    reasons = not_our_copy(target, marker)
    if reasons:
        return reasons
    conf = copy_conf(target)
    if conf['_sections'] or conf.get('_unreadable'):
        reasons.append('snapshots or unknown sections')
    if conf.get('protection') not in (None, '0'):
        reasons.append('protection is set')
    if conf.get('lock'):
        reasons.append('it is locked')
    own_disk = re.compile(rf'({"|".join(map(re.escape, cfg.target_storages))}):vm-{int(target)}-disk-\d+')
    for key, value in conf.items():
        is_disk = DISK_KEY.fullmatch(key) and not is_cdrom(value)
        if (is_disk or re.fullmatch(r'unused\d+|vmstate', key)) and not own_disk.fullmatch(split_value(value)[0]):
            reasons.append(f'{key} is not its own disk')
    for name, text in other_confs().items():
        if re.search(rf'(vm|base)-{int(target)}-', text):
            reasons.append(f'{name} uses disks of the copy')
    return reasons


def modify(target, source, marker, verb, *args, **kwargs):
    """The ONLY way in this program to change a guest."""
    require_test_id(target)
    # Cleaning up has to work even if the guest is not configured any more.
    if type(source) is not int or is_test_id(source) or (verb == 'create' and source not in cfg.guests):
        raise Failed('SAFETY: source and target are unclear')
    if verb not in ('create', 'set', 'start', 'stop', 'destroy'):
        raise Failed('SAFETY: command not allowed')
    forbidden = r'--?(force|purge|skiplock|destroy-unreferenced-disks|live-restore|pool|ha-managed|start$|start=)'
    if any(re.match(forbidden, str(a)) for a in args):
        raise Failed('SAFETY: forbidden option')
    if verb == 'create':
        if not id_is_free(target):
            raise Failed('SAFETY: target ID is no longer free')
    else:
        reasons = may_remove(target, marker) if verb == 'destroy' else not_our_copy(target, marker)
        if reasons:
            raise Failed('SAFETY: ' + '; '.join(reasons))
    return run(['qm', verb, str(target), *map(str, args)], **kwargs)


def restore(target, source, marker, archive, plan, storage, logfile):
    """`qm create --archive` is what qmrestore does, but it accepts our settings right away: from its first moment the
    copy has onboot 0, unplugged network cards and our marker. No --start, no --force."""
    def watch():
        if too_full(pool_usage()[storage]):
            raise Failed(f'{storage} is getting too full, restore aborted')
        if memory_available_mb() < HOST_MEMORY_EMERGENCY_MB:
            raise Skipped('the host is running out of memory, restore aborted', guest=True)

    nets = [x for n in plan['nets'] for x in (f'--{n}', f'virtio,bridge={cfg.bridge},link_down=1')]
    modify(target, source, marker, 'create', '--archive', archive['volid'], '--storage', storage, '--unique', 1,
           '--bwlimit', cfg.restore_limit_mib_s * 1024, '--onboot', 0, '--name', f'restore-test-{source}', '--tags', TAG,
           '--description', f'Automatic backup test, will be removed again. restore-test-marker {marker}',
           '--memory', cfg.copy_memory_mb, '--balloon', 0, '--cores', 2, '--cpuunits', 20, *nets,
           timeout=cfg.max_runtime_minutes * 60, watch=watch, output=logfile, grace=RESTORE_ABORT_TIME, kill=False)


def disarm(target, source, marker):
    """Remove everything from the copy's configuration that could reach beyond the copy."""
    conf = copy_conf(target)
    if conf['_sections']:
        raise Failed('the copy has unexpected sections')
    remove = [k for k in conf if not k.startswith('_') and not ALLOWED_KEYS.fullmatch(k)
              and k not in ('lock', 'digest') and not re.fullmatch(r'unused\d+', k)]
    if remove:
        modify(target, source, marker, 'set', '--delete', ','.join(remove))
    for key, value in conf.items():
        if DISK_KEY.fullmatch(key) and is_cdrom(value) and split_value(value)[0] != 'none':
            modify(target, source, marker, 'set', f'--{key}', 'none,media=cdrom')


def reasons_against_start(target, source, marker, plan):
    """Check the finished configuration of the copy (empty: it may be started)."""
    reasons, conf, disks = may_remove(target, marker), copy_conf(target), set()
    for key, value in conf.items():
        if key.startswith('_'):
            continue
        if not ALLOWED_KEYS.fullmatch(key):
            reasons.append(f'{key} is not allowed')
        elif DISK_KEY.fullmatch(key):
            if not is_cdrom(value):
                disks.add(key)
            elif split_value(value)[0] != 'none':
                reasons.append(f'{key}: a CD is inserted')
        elif re.fullmatch(r'net\d+', key) and split_value(value)[1].get('link_down') != '1':
            reasons.append(f'{key} is not unplugged')
    if disks != set(plan['disks']):
        reasons.append('disks are missing or unexpected')
    if conf.get('onboot', '0') != '0':
        reasons.append('onboot is wrong')
    for key, want in (('memory', str(cfg.copy_memory_mb)), ('balloon', '0'), ('name', f'restore-test-{source}')):
        if conf.get(key) != want:
            reasons.append(f'{key} is wrong')
    return reasons


def status(vmid):
    return run(['qm', 'status', str(int(vmid))])[1].strip().replace('status: ', '')


def remove_copy(target, source, marker):
    # Stop first: if memory is short, nothing may delay that. modify() checks the copy's identity before stopping.
    # Debris of an earlier run is only stopped if it may also be removed: somebody might be working with it by now.
    try:
        running = status(target) != 'stopped'
    except Exception:
        running = True              # when in doubt, stop it
    ours = not not_our_copy(target, marker)
    if running and ours and (state.started == marker or not may_remove(target, marker)):
        modify(target, source, marker, 'stop', '--timeout', 60, timeout=180)
    reasons = may_remove(target, marker)
    if reasons:
        raise Failed(f'copy {target} is left in place, please have a look: ' + '; '.join(reasons))
    for _ in range(30):
        if status(target) == 'stopped':
            break
        time.sleep(min(2, TICK))
    else:
        raise Failed(f'copy {target} cannot be stopped and is left in place')
    release_devices(target)
    modify(target, source, marker, 'destroy', timeout=600, grace=300, kill=False)
    if os.path.lexists(conf_path(target)) or volumes_of(target):
        raise Failed(f'copy {target} was not removed completely')


# ---------------------------------------------------------------- check the copy's disks, never writing to them
def filesystems(device):
    """ext2/3/4 filesystems (offset, length in bytes) on a disk, also inside the VM's own LVM. The layout is read
    directly, so a volume group of the guest is never activated on the host (their names often collide)."""
    fd = os.open(device, os.O_RDONLY | os.O_CLOEXEC)
    try:
        end = os.lseek(fd, 0, os.SEEK_END)
        parts = []
        header = os.pread(fd, 512, 512)
        if header[:8] == b'EFI PART':
            lba, count, size = struct.unpack_from('<QII', header, 72)
            if not (count <= 1024 and 128 <= size <= 1024):
                raise Failed('partition table is unreadable')
            table = os.pread(fd, count * size, lba * 512)
            for i in range(count):
                entry = table[i * size:(i + 1) * size]
                if len(entry) >= 48 and any(entry[:16]):
                    first, last = struct.unpack_from('<QQ', entry, 32)
                    parts.append((first * 512, (last - first + 1) * 512))
        elif os.pread(fd, 2, 510) == b'\x55\xaa':
            for i in range(4):
                entry = os.pread(fd, 16, 446 + 16 * i)
                first, count = struct.unpack_from('<II', entry, 8)
                if entry[4] and count:
                    parts.append((first * 512, count * 512))
        parts.append((0, end))

        def is_ext(offset):
            return os.pread(fd, 2, offset + 1080) == b'\x53\xef'

        found = []
        for offset, length in parts:
            if offset < 0 or offset + length > end:
                continue
            if is_ext(offset):
                found.append((offset, length))
            elif offset or len(parts) == 1:
                found += [(offset + o, n) for o, n in lvm_volumes(fd, offset)
                          if offset + o + n <= end and is_ext(offset + o)]
        return found
    finally:
        os.close(fd)


def lvm_volumes(fd, base):
    """Contiguous linear volumes (offset, length) of a physical volume that starts at <base>."""
    for sector in range(4):
        label = os.pread(fd, 512, base + sector * 512)
        if label[:8] == b'LABELONE' and label[24:32] == b'LVM2 001':
            break
    else:
        return []
    # The PV header holds two zero-terminated lists: data areas, then metadata areas.
    pos, metadata = struct.unpack_from('<I', label, 20)[0] + 40, []
    for area in range(2):
        while pos + 16 <= 512:
            offset, size = struct.unpack_from('<QQ', label, pos)
            pos += 16
            if not offset:
                break
            if area:
                metadata.append((offset, size))
    if not metadata:
        return []
    offset, size = metadata[0]
    header = os.pread(fd, 512, base + offset)
    if header[4:20] != b' LVM2 x[5A%r0N*>':
        return []
    text_offset, text_size = struct.unpack_from('<QQ', header, 40)
    if not 0 < text_size < size:
        return []
    raw = os.pread(fd, min(text_size, size - text_offset), base + offset + text_offset)
    if len(raw) < text_size:        # ring buffer
        raw += os.pread(fd, text_size - len(raw), base + offset + 512)
    text = raw.decode('utf-8', 'replace')
    extent, start = re.search(r'\bextent_size = (\d+)', text), re.search(r'\bpe_start = (\d+)', text)
    if not extent or not start or len(re.findall(r'\bpe_start = ', text)) != 1 or 'logical_volumes {' not in text:
        return []
    extent, start, volumes = int(extent[1]), int(start[1]), []
    for block in re.split(r'\bsegment_count = ', text.split('logical_volumes {', 1)[1])[1:]:
        m = re.match(r'1\s.*?extent_count = (\d+).*?type = "striped"\s+stripe_count = 1.*?stripes = \[\s*"pv0", (\d+)\s*\]',
                     block, re.S)
        if m:
            volumes.append(((start + int(m[2]) * extent) * 512, int(m[1]) * extent * 512))
    return volumes


def volume_of_copy(target, value):
    require_test_id(target)
    m = re.fullmatch(rf'([^:]+):(vm-{int(target)}-disk-\d+)', split_value(value)[0])
    vg = {s: v for s, v, _ in thin_pools()}.get(m[1]) if m else None
    if not vg:
        raise Failed('SAFETY: not a disk of the copy')
    return vg, m[2]


def release_devices(target):
    """Release our own mount, overlay and loop devices (only below RUN_DIR and only on disks of the copy)."""
    require_test_id(target)
    mountpoint = f'{RUN_DIR}/disk'
    if os.path.ismount(mountpoint):
        run(['umount', mountpoint], timeout=120)
    _, text = run(['dmsetup', 'ls'])
    if f'restore-test-{target}' in [line.split()[0] for line in text.splitlines() if line.strip()]:
        run(['dmsetup', 'remove', '--retry', f'restore-test-{target}'])
    # The kernel calls the device /dev/dm-N, so both sides are resolved before they are compared.
    own = {os.path.realpath(f'{DEV}/{v}') for v in volumes_of(target)
           if re.fullmatch(rf'[^/]+/vm-{int(target)}-disk-\d+', v) and os.path.exists(f'{DEV}/{v}')}
    overlay = re.compile(rf'{re.escape(os.path.realpath(STATE_DIR))}/work-{MARKER.pattern}/overlay')

    def loops():
        _, text = run(['losetup', '--list', '--noheadings', '--raw', '--output', 'NAME,BACK-FILE'])
        rows = [line.split() for line in text.splitlines()]
        return [r[0] for r in rows if len(r) == 2 and (os.path.realpath(r[1]) in own or overlay.fullmatch(r[1]))]

    for loop in loops():
        run(['losetup', '-d', loop])
    for _ in range(5):              # udev sometimes keeps the device open for a moment
        if not loops():
            return
        time.sleep(min(1, TICK))
    raise Failed(f'a loop device on copy {target} cannot be released, the copy is left in place')


def copy_file(source, target, limit):
    """Copy at most <limit> bytes and stay interruptible. Never follows a link."""
    with open(os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as f, open(target, 'xb') as out:
        while limit > 0 and (block := f.read(min(limit, 2**20))):
            time_left(1)
            out.write(block)
            limit -= len(block)


def sqlite_ok(source, work):
    """Copy a database including its WAL into our work folder and check it there. None: too big to check."""
    sizes = {}
    for e in ('', '-wal'):
        with contextlib.suppress(FileNotFoundError):
            st = os.lstat(source + e)
            if not stat.S_ISREG(st.st_mode):        # a link or a device could lead to the host's own files
                return False
            sizes[e] = st.st_size
    size = sum(sizes.values())
    if size > 2e9 or shutil.disk_usage(work).free < size + DISK_HEADROOM:
        return None
    target = f'{work}/check.db'
    try:
        for e, length in sizes.items():
            copy_file(source + e, target + e, length)
        with contextlib.closing(sqlite3.connect(target)) as db:
            return db.execute('pragma integrity_check').fetchone()[0] == 'ok'
    except sqlite3.DatabaseError:
        return False
    finally:
        for e in ('', '-wal', '-shm'):
            if os.path.exists(target + e):
                os.unlink(target + e)


# What e2fsck may report after a backup of a running VM: replaying the journal, removing files that were deleted but
# still open, and totals in the superblock (the kernel writes them only on unmount). Everything else is damage.
E2FSCK_NORMAL = re.compile('|'.join((
    r'', r'e2fsck \S+ \(.*\)', r'Pass \d[A-Z]?: .*', r'Fix\? yes', r'(\S+: )?recovering journal',
    r'(\S+: )?\*{5} FILE SYSTEM WAS MODIFIED \*{5}', r'(\S+: )?\d+/\d+ files \(.*\), \d+/\d+ blocks',
    r'(Clearing|Truncating) orphaned inode \d+ \(uid=\d+, gid=\d+, mode=\d+, size=\d+\)',
    r'Free (blocks|inodes) count wrong \(\d+, counted=\d+\)\.',
)))
E2FSCK_KINDS = ('bitmap', 'ref count', 'deleted/unused', 'checksum', 'illegal', 'invalid', 'corrupt', 'journal', 'group')


def judge_e2fsck(code, text):
    """Damage according to the output of `e2fsck -y`; '' = none. Never quotes the output, it contains file names."""
    lines = [x for x in map(str.strip, text.splitlines()) if not E2FSCK_NORMAL.fullmatch(x)]
    if not lines and code in (0, 1):
        return ''
    kinds = [k for k in E2FSCK_KINDS if any(k in x.lower() for x in lines)]
    return f'e2fsck {code}, {len(lines)} messages' + (f' ({", ".join(kinds)})' if kinds else '')


def new_loop(*args):
    device = run(['losetup', '--find', '--show', *args])[1].strip()
    if not re.fullmatch(rf'{re.escape(DEV)}/loop\d+', device):
        raise Failed('unclear loop device')
    return device


def check_with_journal(target, loop, size, work):
    """Open journal: check completely without writing to the disk. e2fsck replays the journal and repairs, but all
    changes go to a file in our work folder (dm-snapshot); the disk below is attached read-only.
    Returns the damage, '' = none, None = not checked (not enough space)."""
    require_test_id(target)
    if shutil.disk_usage(work).free < OVERLAY_SIZE + DISK_HEADROOM:
        return None
    overlay, name = f'{work}/overlay', f'restore-test-{target}'
    with open(os.open(overlay, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as f:
        f.truncate(OVERLAY_SIZE)
    side = new_loop(overlay)
    run(['dmsetup', 'create', name, '--table', f'0 {size // 512} snapshot {loop} {side} N 8'])
    device = f'{DEV}/mapper/{name}'
    code, text = run(['e2fsck', '-f', '-y', '-E', 'no_optimize_extents', device], timeout=1800, check=False)
    damage = judge_e2fsck(code, text)
    if not damage:                  # cross-check: now everything has to be clean
        code, _ = run(['e2fsck', '-f', '-n', '-E', 'no_optimize_extents', device], timeout=1800, check=False)
        if code:
            damage = f'still not clean after replaying the journal, e2fsck {code}'
    _, text = run(['dmsetup', 'status', name])
    if not re.search(r' snapshot \d+/\d+ ', text):
        raise Failed('filesystem check aborted, the overlay is full or invalid')
    run(['dmsetup', 'remove', '--retry', name])
    run(['losetup', '-d', side])
    os.unlink(overlay)
    return damage


def check_filesystem(target, loop, size, work, result):
    """Returns (list of damages, was it checked completely?)"""
    damages = []
    _, header = run(['dumpe2fs', '-h', loop], timeout=120)
    if re.search(r'^Filesystem state:.*error|^FS Error count:', header, re.M):
        damages.append('the kernel has recorded errors')
    # An open journal or orphaned inodes are normal in a backup of a running VM (the guest cleans up when it boots).
    # `e2fsck -n` alone would always report errors in that case.
    if re.search(r'needs_recovery|orphan_present|^First orphan inode', header, re.M):
        result['open_journals'] += 1
        damage = check_with_journal(target, loop, size, work)
    else:
        code, _ = run(['e2fsck', '-f', '-n', '-E', 'no_optimize_extents', loop], timeout=1800, check=False)
        damage = f'e2fsck {code}' if code else ''
    if damage:
        damages.append(damage)
    return damages, damage is not None


def look_for_files(root, missing, work, result, damages):
    """Tick off entries of `expect` found on this filesystem."""
    for item in sorted(missing):
        kind, path = item.split(':', 1)
        path = os.path.realpath(f'{root}/{path.lstrip("/")}')
        if not path.startswith(os.path.realpath(root) + '/'):
            continue                # a symlink must not lead out of the copy into the host's own files
        if kind == 'dir':
            if os.path.isdir(path) and os.listdir(path):
                missing.discard(item)
        elif os.path.isfile(path) and os.path.getsize(path):
            missing.discard(item)
            if kind == 'sqlite':
                ok = sqlite_ok(path, work)
                if ok is None:
                    result['databases_unchecked'] += 1
                elif not ok:
                    damages.append(f'database {os.path.basename(path)} is damaged')


def check_disks(target, source, marker, work, damages):
    """damages: list owned by the caller, so that findings survive even if the time runs out."""
    reasons = may_remove(target, marker)
    if reasons:
        raise Failed('SAFETY: ' + '; '.join(reasons))
    if status(target) != 'stopped':
        raise Failed('the copy is running unexpectedly')
    guest = cfg.guests[source]
    missing = set(guest.expect)
    result = {'filesystems': 0, 'checked': 0, 'open_journals': 0, 'databases_unchecked': 0}
    mountpoint = f'{RUN_DIR}/disk'
    os.makedirs(mountpoint, mode=0o700, exist_ok=True)
    for key, value in sorted(copy_conf(target).items()):
        if not DISK_KEY.fullmatch(key) or is_cdrom(value) or key.startswith(('efidisk', 'tpmstate')):
            continue
        vg, lv = volume_of_copy(target, value)
        device = f'{DEV}/{vg}/{lv}'
        run(['lvchange', '-ay', '-K', f'{vg}/{lv}'])
        try:
            for offset, size in filesystems(device):
                result['filesystems'] += 1
                loop = new_loop('--read-only', '--offset', str(offset), '--sizelimit', str(size), device)
                found, complete = check_filesystem(target, loop, size, work, result)
                damages += [f'filesystem on {key} is damaged ({d})' for d in found]
                result['checked'] += complete and not found
                run(['mount', '-t', 'ext4', '-o', 'ro,noload,errors=continue,nodev,nosuid,noexec', loop, mountpoint],
                    timeout=120)
                look_for_files(mountpoint, missing, work, result, damages)
                run(['umount', mountpoint], timeout=120)
                run(['losetup', '-d', loop])
        finally:
            with cleanup_mode():
                release_devices(target)
                run(['lvchange', '-an', f'{vg}/{lv}'], check=False)
    if result['filesystems'] < guest.min_filesystems:
        damages.append(f'found only {result["filesystems"]} of {guest.min_filesystems} filesystems')
    if missing:
        damages.append(f'{len(missing)} of {len(guest.expect)} expected files are missing: {", ".join(sorted(missing))}')
    if damages:
        raise Failed('; '.join(damages))
    return result


# ---------------------------------------------------------------- start the copy and look inside
def ask_guest(vmid, source, mode):
    """Run the guest's check script through the guest agent. Only NAME=NUMBER lines are accepted as an answer."""
    if vmid not in cfg.guests and not is_test_id(vmid):
        raise Failed('SAFETY: guest ID')
    with open(cfg.guests[source].check, 'rb') as f:
        script = f.read()
    code, text = run(['qm', 'guest', 'exec', str(vmid), '--timeout', '240', '--pass-stdin', '1', '--', '/bin/sh', '-s', mode],
                     timeout=300, stdin=script, check=False, watch=guard_memory)
    if code:
        return {}
    try:
        answer = json.loads(text).get('out-data', '')
    except (ValueError, AttributeError):
        return {}
    values = {m[1]: int(m[2]) for m in re.finditer(r'^([a-z][a-z0-9_]*)=(-?\d+)$', answer, re.M)}
    return values if values.pop('end', 0) == 1 else {}      # without the last line the script did not finish


def judge_guest(copy, live):
    """Reasons why the content of the copy is not right.

    ok_X must be 1. X_running must reach X_expected. count_X must be greater than 0 and, if the live guest was asked,
    close to its number."""
    if not copy:
        return ['the check script did not answer']
    reasons = []
    for key, value in copy.items():
        if key.startswith('ok_') and value != 1:
            reasons.append(f'{key[3:]} failed')
        elif key.endswith('_expected') and copy.get(key[:-9] + '_running', 0) < value:
            reasons.append(f'only {copy.get(key[:-9] + "_running", 0)} of {value} {key[:-9]} are running')
        elif key.startswith('count_'):
            reference = live.get(key, -1)
            if value < 0:
                reasons.append(f'{key[6:]} cannot be queried')
            elif value == 0 and reference != 0:
                reasons.append(f'{key[6:]} is empty')
            elif reference >= 0 and abs(value - reference) > max(20, cfg.count_tolerance_percent / 100 * reference):
                reasons.append(f'{key[6:]} differs a lot (copy {value}, live {reference})')
    return reasons


BOOT_FAILURE = re.compile(r'the copy (does not boot|is not started|boots, but)|qm start')
ONLY_SLOW = re.compile(r'only \d+ of \d+ \w+ are running|\w+ cannot be queried')


def boot_test(target, source, marker, plan):
    reasons = reasons_against_start(target, source, marker, plan)
    if reasons:
        raise Failed('the copy is not started: ' + '; '.join(reasons))
    state.swap_before, state.started = swap_used_mb(), marker
    modify(target, source, marker, 'start', timeout=180, watch=guard_memory, grace=60)
    try:                            # if memory runs out, the kernel should pick the copy first
        pid = int(read(QEMU_PID % target).strip())
        if b'restore-test-' in read(f'{PROC}/{pid}/cmdline').encode():
            with open(f'{PROC}/{pid}/oom_score_adj', 'w') as f:
                f.write('1000')
    except (OSError, ValueError):
        log('Note: oom_score_adj was not set')

    def wait(limit, question):
        end = time.monotonic() + time_left(limit)
        while True:
            check_interrupt()
            guard_memory()
            if question():
                return True
            if time.monotonic() >= end:
                time_left(1)        # whole run over: TimeUp, not "does not boot"
                return False
            time.sleep(TICK)

    begin = time.monotonic()
    if not wait(cfg.boot_timeout_minutes * 60, lambda: run(['qm', 'agent', str(target), 'ping'], timeout=30, check=False,
                                                             watch=guard_memory)[0] == 0):
        raise Failed(f'the copy does not boot (no answer from its guest agent within {cfg.boot_timeout_minutes:g} minutes)')
    result = {'agent_after_s': int(time.monotonic() - begin)}
    guest = cfg.guests[source]
    if not guest.check:
        return result
    live = ask_guest(source, source, 'live') if guest.compare_with_live else {}
    answer = {}

    def healthy():
        answer.clear()
        answer.update(ask_guest(target, source, 'copy'))
        return not judge_guest(answer, live)

    if not wait(SERVICES_TIME, healthy):
        reasons = judge_guest(answer, live)
        # Services are not up, but the copy demonstrably lacks memory: that is the test's fault, not the backup's.
        starved = answer.get('oom_kills', 0) > 0 or answer.get('memory_pressure', 0) >= 20
        if starved and all(ONLY_SLOW.fullmatch(r) for r in reasons):
            raise Skipped(f'{cfg.copy_memory_mb} MB are not enough for the copy ({"; ".join(reasons)})')
        raise Failed('the copy boots, but: ' + '; '.join(reasons))
    result['copy'] = dict(answer)
    if guest.compare_with_live:
        result['live'] = live or 'no answer'
    return result


# ---------------------------------------------------------------- before/after comparison
def snapshot_of_host():
    """State of everything that must stay the same."""
    result = {f'config {n}': hashlib.sha256(t.encode()).hexdigest() for n, t in other_confs().items()}
    for f in ('storage.cfg', 'jobs.cfg', 'user.cfg', 'datacenter.cfg'):
        result[f'file {f}'] = hashlib.sha256(read(f'{PVE}/{f}', '').encode()).hexdigest()
    for line in run(['qm', 'list'])[1].splitlines()[1:]:
        x = line.split()
        if len(x) > 2 and not is_test_id(x[0]):
            result[f'status {x[0]}'] = next((w for w in x[2:] if w in ('running', 'stopped', 'paused')), '?')
    for v in lvs():
        if not any(is_test_id(n) for n in re.findall(r'\d+', v['lv_name'])):
            result[f"volume {v['vg_name']}/{v['lv_name']}"] = [v['lv_uuid'], v['lv_size']]
    backups = 0
    for f in os.scandir(dump_dir()):
        if f.is_file():
            st = f.stat()
            result[f'backup {f.name}'] = [st.st_size, st.st_mtime_ns]
            backups += 1
    if not backups:
        raise Skipped('the backup folder is empty or not mounted')
    return result


def differences(before, after):
    """(alarms, notes): missing or changed is an alarm, something new is a note."""
    alarms = [f'{k} is missing' if k not in after else f'{k} has changed' for k in before if after.get(k) != before[k]]
    return alarms, [f'{k} is new' for k in after if k not in before]


# ---------------------------------------------------------------- the run
def next_guest(history):
    """The guest whose last attempt is the longest ago; ties are resolved by the order in the configuration."""
    order = list(cfg.guests)
    return min(order, key=lambda v: (history.get(str(v), {}).get('attempt', 0), order.index(v)))


def remove_work_folder(path):
    """Only our own work folders, never across a mount or a link."""
    folder, name = os.path.split(path)
    if folder != STATE_DIR or not re.fullmatch('work-' + MARKER.pattern, name) or os.path.islink(path):
        raise Failed('SAFETY: not our folder')
    if not os.path.lexists(path):
        return
    device = os.stat(STATE_DIR).st_dev
    folders = [path] + [f'{root}/{x}' for root, dirs, files in os.walk(path) for x in dirs + files]
    if any(os.lstat(f).st_dev != device for f in folders):
        raise Failed('SAFETY: something is mounted in the work folder')
    shutil.rmtree(path)


def config_of_note(note):
    """The copy is judged by the ID range and storages it was created with, even if the configuration has changed since."""
    ids, names = note.get('test_ids', cfg.test_ids), note.get('target_storages', cfg.target_storages)
    if not (isinstance(ids, list) and len(ids) == 2 and all(type(i) is int for i in ids) and 100 <= ids[0] <= ids[1] < ids[0] + 20
            and isinstance(names, list) and all(isinstance(n, str) for n in names)) \
            or any(ids[0] <= g <= ids[1] for g in cfg.guests):
        raise Failed(f'SAFETY: {STATE_DIR}/copy.json is invalid')
    return dataclasses.replace(cfg, test_ids=ids, target_storages=names)


def remove_noted_copy(target, source, marker):
    if not is_test_id(target) or not MARKER.fullmatch(str(marker)):
        raise Failed(f'SAFETY: {STATE_DIR}/copy.json is invalid')
    if os.path.lexists(conf_path(target)):
        remove_copy(target, source, marker)
    elif volumes_of(target):
        raise Failed(f'disks of {target} exist without a configuration, they are left in place, please have a look')
    remove_work_folder(f'{STATE_DIR}/work-{marker}')


def clean_up():
    """Remove the copy named in the note, and only if its marker matches. A stop signal has to wait for this."""
    global cfg
    note_file, removed, original = f'{STATE_DIR}/copy.json', None, cfg
    with cleanup_mode():
        if os.path.exists(note_file):
            note = read_json(note_file, None)
            if not isinstance(note, dict) or not {'target', 'source', 'marker'} <= set(note):
                raise Failed(f'{note_file} is unreadable, please have a look')
            cfg = config_of_note(note)
            try:
                remove_noted_copy(note['target'], note['source'], note['marker'])
            finally:
                cfg = original
            os.unlink(note_file)
            removed = note['target']
        for name in os.listdir(STATE_DIR):
            if re.fullmatch('work-' + MARKER.pattern, name):
                remove_work_folder(f'{STATE_DIR}/{name}')
        return removed


def limit_scope(result, reason):
    result['scope'] = 'limited'
    result['reason'] = '; '.join(filter(None, (result.get('reason'), reason)))


def test_guest(source, result):
    check = cfg.guests[source].check
    if check and not os.path.isfile(check):
        raise Failed(f'check script {check} does not exist')
    archive = newest_archive(source)
    plan = make_plan(archive_conf(archive['volid']))
    needed, left = time_needed(archive), time_left(math.inf)
    if needed > left:
        raise Skipped(f'not enough time for guest {source}: needs about {needed / 60:.0f} min, {left / 60:.0f} min left')
    storage, data, meta = choose_storage(plan['bytes'])
    target = free_id()
    marker = f'RT-{time.strftime("%Y%m%d%H%M%S")}-{secrets.token_hex(8)}'
    result.update(backup=archive['file'], target=target, storage=storage, pool_at_most_percent=[data, meta], marker=marker)
    log(f'Testing {source} from {archive["file"]} as {target} on {storage}')
    before = snapshot_of_host()
    work = f'{STATE_DIR}/work-{marker}'
    problems, damages, stopped_by = [], [], None
    hard, waitable = obstacles()    # preparing takes a while: look again right before touching anything
    if hard or waitable:
        raise Skipped('; '.join(hard + waitable))
    write(f'{STATE_DIR}/copy.json', json.dumps({
        'target': target, 'source': source, 'marker': marker,
        'test_ids': cfg.test_ids, 'target_storages': cfg.target_storages}))
    try:
        os.mkdir(work, 0o700)
        begin = time.monotonic()
        restore(target, source, marker, archive, plan, storage, f'{STATE_DIR}/runs/{marker}.log')
        result['restore_s'] = int(time.monotonic() - begin)
        disarm(target, source, marker)
        reasons = reasons_against_start(target, source, marker, plan)
        if reasons:
            raise Failed('the copy is not clean: ' + '; '.join(reasons))
        if too_full(pool_usage()[storage]):
            raise Failed(f'{storage} is too full after the restore')
        disks = result['disks'] = check_disks(target, source, marker, work, damages)
        result['scope'] = 'full'
        available = result['host_memory_available_mb'] = memory_available_mb()
        if available < cfg.copy_memory_mb + cfg.host_reserve_mb:
            limit_scope(result, f'only {available} MB of memory available, copy not started')
        else:
            try:
                result['boot'] = boot_test(target, source, marker, plan)
            except Skipped as e:
                limit_scope(result, f'{e}, copy stopped')
        if disks['checked'] < disks['filesystems']:
            limit_scope(result, 'not enough disk space on the host for the complete filesystem check')
        if not disks['filesystems']:
            limit_scope(result, 'no ext2/3/4 filesystem found, disks not checked')
        if disks['databases_unchecked']:
            limit_scope(result, 'a database file was too big to be checked')
    except (TimeUp, Skipped, Interrupted) as e:
        stopped_by = e
        problems += damages         # damage that was already found stays a failure
    except Failed as e:
        problems.append(str(e))
    except Exception as e:
        problems.append(f'{type(e).__name__}: {e}')
    finally:
        with cleanup_mode():
            try:
                clean_up()
            except Exception as e:
                problems.append(f'cleanup: {e}')
            try:
                alarms, result['notes'] = differences(before, snapshot_of_host())
                if alarms:
                    problems.append('ALARM, changed during the run: ' + ', '.join(alarms[:10]))
            except Exception as e:
                problems.append(f'before/after comparison impossible: {e}')
    if problems:
        raise Failed(' | '.join(([str(stopped_by)] if stopped_by else []) + problems))
    if stopped_by:
        raise stopped_by


def overall_state(history, now):
    """(errors, warnings) over all guests, not only the one of the latest run"""
    errors, warnings = [], []
    if history.get('general_error'):
        errors.append(history['general_error'])
    for vmid in cfg.guests:
        h = history.get(str(vmid), {})
        since = h.get('since', now)     # when this guest was seen in the configuration for the first time
        if h.get('error'):
            errors.append(f'guest {vmid}: {h["error"]}')
        if now - max(h.get('ok', 0), since) > cfg.max_days_without_success * 86400:
            errors.append(f'guest {vmid}: no successful test for more than {cfg.max_days_without_success:g} days')
        elif now - max(h.get('full_ok', 0), since) > cfg.max_days_without_full_test * 86400:
            warnings.append(f'guest {vmid}: only limited tests for more than {cfg.max_days_without_full_test:g} days')
    if history.get('foreign_ids'):
        warnings.append(f'debris or foreign guests in the test ID range {history["foreign_ids"]}, please have a look')
    return errors, warnings


def save(result, history, now):
    text = json.dumps(result, indent=1, ensure_ascii=False)
    write(f'{STATE_DIR}/last.json', text)
    write(f'{STATE_DIR}/runs/{time.strftime("%Y%m%d-%H%M%S", time.localtime(result["begin"]))}.json', text)
    write(f'{STATE_DIR}/history.json', json.dumps(history, indent=1, ensure_ascii=False))
    if result['result'] == 'skipped':       # nothing was tested: report nothing new and leave an existing alarm alone
        return
    if result['result'] == 'ok':
        write(f'{STATE_DIR}/last_ok', f'{int(now)}\n')
    errors, warnings = overall_state(history, now)
    for name, lines in (('last_error', errors), ('last_warning', warnings)):
        if lines:
            write(f'{STATE_DIR}/{name}', '\n'.join(lines) + '\n')
        elif os.path.exists(f'{STATE_DIR}/{name}'):
            os.unlink(f'{STATE_DIR}/{name}')


def do_run(guest, only_cleanup=False):
    for d in (STATE_DIR, f'{STATE_DIR}/runs', RUN_DIR):
        os.makedirs(d, mode=0o700, exist_ok=True)
    now = time.time()
    limit = min(cfg.max_runtime_minutes * 60, seconds_to_blackout(now))
    state.deadline = time.monotonic() + max(limit, 60)
    history = read_json(f'{STATE_DIR}/history.json', {})
    for vmid in cfg.guests:
        history.setdefault(str(vmid), {}).setdefault('since', int(now))
    result = {'begin': int(now), 'result': 'failed'}
    source = None
    try:
        if only_cleanup:            # also after a hard abort (ExecStopPost), whatever else is going on on the host
            removed = clean_up()
            log(f'Removed copy {removed}.' if removed else 'Nothing to clean up.')
            return 0
        if limit < time_after_restore():
            raise Skipped('not enough time before the next blackout time')
        reasons = wait_for_good_moment()
        if reasons:
            raise Skipped('; '.join(reasons))
        removed = clean_up()
        history.pop('general_error', None)
        if removed:
            result['removed_debris'] = removed
            log(f'Removed copy {removed} left over from an earlier run')
        history['foreign_ids'] = [v for v in cfg.ids() if not id_is_free(v)]
        source = result['guest'] = guest or next_guest(history)
        h = history[str(source)]
        try:
            test_guest(source, result)
        except Skipped as e:
            if e.guest:
                h['attempt'] = int(now)
            raise
        except TimeUp:
            h['attempt'] = int(now)         # next time it is another guest's turn
            raise
        except Interrupted:
            raise
        except Exception as e:
            h.update(attempt=int(now), error=str(e)[:400])
            raise
        h.update(attempt=int(now), ok=int(now), scope=result['scope'])
        booted = 'boot' in result
        if booted:
            h['full_ok'] = int(now)
        # An error seen in the running copy is only disproved once a copy has come up completely again.
        if booted or not BOOT_FAILURE.search(h.get('error', '')):
            h.pop('error', None)
        result['result'] = 'ok'
    except (Skipped, TimeUp, Interrupted) as e:
        result.update(result='skipped', reason=str(e))
    except Exception as e:
        result['error'] = str(e)[:800] or type(e).__name__
        if only_cleanup:
            previous = read_json(f'{STATE_DIR}/last.json', {})
            result['previous_run'] = {k: v for k, v in previous.items() if k != 'previous_run'}
        if source is None:
            history['general_error'] = result['error'][:400]
    result['duration_s'] = int(time.time() - now)
    with cleanup_mode():
        save(result, history, time.time())
    log(json.dumps(result, indent=1, ensure_ascii=False))
    return 1 if result['result'] == 'failed' else 0


def dry_run(guest):
    """Only read: write no file, create nothing, modify nothing."""
    hard, waitable = obstacles()
    reasons = hard + [f'{x} (a run would wait up to {cfg.max_wait_minutes} min)' for x in waitable]
    log('Right now: ' + ('a run would be SKIPPED, ' + '; '.join(reasons) if reasons else 'good moment for a run'))
    limit = min(cfg.max_runtime_minutes * 60, seconds_to_blackout())
    log(f'Time available: {max(0, limit) / 60:.0f} min')
    log(f'Real runs enabled ({ENABLED_FILE}): ' + ('yes' if os.path.exists(ENABLED_FILE) else 'no'))
    log('Copy left over from an earlier run: ' + ('yes' if os.path.exists(f'{STATE_DIR}/copy.json') else 'no'))
    for name, p in pool_usage().items():
        log(f'Storage {name}: {p["data"]:.1f} % data and {p["meta"]:.1f} % metadata of {p["size"] / 2**30:.0f} GiB used')
    timers = run(['systemctl', 'list-timers', '--all', '--output=json', '--no-pager'], check=False)[1]
    for unit in cfg.avoid_timers:
        if f'"{unit}"' not in timers:
            log(f'Note: {unit} from avoid_timers does not exist or is not active')
    available, needed = memory_available_mb(), cfg.copy_memory_mb + cfg.host_reserve_mb
    log(f'Memory: {available} MB available, {needed} MB needed: '
        + ('full test' if available >= needed else 'limited test (disks are checked, the copy is not started)'))
    log(f'Test ID: {free_id()}')
    first, failed = guest or next_guest(read_json(f'{STATE_DIR}/history.json', {})), False
    for vmid in [guest] if guest else cfg.guests:
        try:
            if cfg.guests[vmid].check and not os.path.isfile(cfg.guests[vmid].check):
                raise Failed(f'check script {cfg.guests[vmid].check} does not exist')
            a = newest_archive(vmid)
            p = make_plan(archive_conf(a['volid']))
            storage, data, _ = choose_storage(p['bytes'])
            log(f'{"->" if vmid == first else "  "} {vmid}: {a["file"]} ({a["bytes"] / 1e9:.1f} GB, about '
                f'{time_needed(a) / 60:.0f} min), disks {p["bytes"] / 2**30:.0f} GiB on {storage} (at most {data} % used)'
                f'; removed from the copy: {", ".join(p["removed"]) or "nothing"}'
                f'; unplugged: {", ".join(p["nets"]) or "nothing"}'
                + (f'; NOT in the backup: {", ".join(p["not_saved"])}' if p['not_saved'] else ''))
        except (Skipped, Failed) as e:
            log(f'   {vmid}: {e}')
            failed = True
    return int(failed)


def show_status():
    """Overall state for humans and monitoring: exit code 1 if a test failed or is overdue."""
    history = read_json(f'{STATE_DIR}/history.json', None)
    if history is None:
        log('No run yet.')
        return 1

    def day(stamp):
        return time.strftime('%Y-%m-%d', time.localtime(stamp)) if stamp else 'never'

    for vmid in cfg.guests:
        h = history.get(str(vmid), {})
        log(f'{vmid}: last success {day(h.get("ok"))}, last full test {day(h.get("full_ok"))}, '
            f'last attempt {day(h.get("attempt"))}')
    errors, warnings = overall_state(history, time.time())
    for x in errors:
        log(f'ERROR: {x}')
    for x in warnings:
        log(f'WARNING: {x}')
    return int(bool(errors))


def main():
    global cfg
    p = argparse.ArgumentParser(prog='pve-restore-test', description='Restore test for Proxmox VE backups (vzdump)')
    mode = p.add_mutually_exclusive_group()
    mode.add_argument('--dry-run', action='store_true', help='only read, and show what a run would do')
    mode.add_argument('--status', action='store_true', help='show the state of all guests; exit code 1 on errors')
    mode.add_argument('--cleanup', action='store_true', help='only remove what an aborted run has left behind')
    p.add_argument('--guest', type=int, metavar='ID', help='test this guest instead of the next one in turn')
    p.add_argument('--config', default=CONFIG_FILE, help=f'default: {CONFIG_FILE}')
    p.add_argument('--version', action='version', version=f'%(prog)s {VERSION}')
    o = p.parse_args()
    try:
        cfg = load_config(o.config)
    except (OSError, ValueError) as e:
        log(f'{o.config}: {e}')
        if not o.cleanup:
            return 2
        cfg = Config()              # the note about the copy contains everything that is needed to remove it
    if o.guest is not None and o.guest not in cfg.guests:
        log(f'Guest {o.guest} is not configured.')
        return 2
    if os.geteuid() != 0:
        log('This program has to run as root.')
        return 2
    if o.status:
        return show_status()
    if o.dry_run:
        try:
            return dry_run(o.guest)
        except (Skipped, Failed) as e:
            log(f'Problem: {e}')
            return 1
    if not o.cleanup and not os.path.exists(ENABLED_FILE):
        log(f'Real runs are not enabled ({ENABLED_FILE} does not exist). Nothing was done.')
        return 0
    os.umask(0o077)
    os.makedirs(RUN_DIR, mode=0o700, exist_ok=True)
    with open(f'{RUN_DIR}/lock', 'w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            log('Another run is in progress.')
            return 0
        for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(s, on_signal)
        return do_run(o.guest, o.cleanup)


if __name__ == '__main__':
    sys.exit(main())
