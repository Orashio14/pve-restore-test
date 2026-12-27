#!/usr/bin/env python3
"""Do the tests notice if a safety rule disappears? Switches off one rule at a time in a temporary copy of the program
and expects the tests to fail. Run: python3 tests/mutation_check.py [part of a name]   (takes several minutes)"""
import concurrent.futures
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
RULES = {
    'control, nothing changed': ('', ''),
    'target ID is not checked': ("    require_test_id(target)\n    # Cleaning", '    # Cleaning'),
    'forbidden options are allowed': ("raise Failed('SAFETY: forbidden option')", 'pass'),
    'verb is not checked': ("raise Failed('SAFETY: command not allowed')", 'pass'),
    'free ID is not checked again': ('        if not id_is_free(target):\n            raise', '        if False:\n            raise'),
    'database log may be a link': ("if not stat.S_ISREG(st.st_mode):", 'if False:'),
    'range in the note is not checked': ('or any(ids[0] <= g <= ids[1] for g in cfg.guests):', 'or False:'),
    'marker is ignored': ('if marker_in(conf) != marker:', 'if False:'),
    'several markers are accepted': ('if len(m) == 1 and MARKER', 'if m and MARKER'),
    'tag is ignored': ("if TAG not in re.split(r'[;, ]', conf.get('tags', '')):", 'if False:'),
    'name is ignored': ("if not re.fullmatch(r'restore-test-\\d+', conf.get('name', '')):", 'if False:'),
    'snapshots are ignored': ("if conf['_sections'] or conf.get('_unreadable'):\n        reasons", 'if False:\n        reasons'),
    'protection is ignored': ("if conf.get('protection') not in (None, '0'):", 'if False:'),
    'lock of the copy is ignored': ("    if conf.get('lock'):\n        reasons", '    if False:\n        reasons'),
    'foreign disks are ignored': ('and not own_disk.fullmatch(split_value(value)[0]):', 'and False:'),
    'disks used elsewhere are ignored': ("if re.search(rf'(vm|base)-{int(target)}-', text):", 'if False:'),
    'disks without a configuration are ignored': ('elif volumes_of(target):\n        raise', 'elif False:\n        raise'),
    'logical volumes do not occupy an ID': ('    if volumes_of(vmid):\n        return False\n', ''),
    'firewall file does not occupy an ID': ("os.path.lexists(f'{PVE}/firewall/{vmid}.fw')", 'False'),
    'unreachable storage is ignored': ("if status != 'active':\n            raise", 'if False:\n            raise'),
    'network stays connected': (',link_down=1', ''),
    'network is not checked': ("get('link_down') != '1'", "get('link_down') == 'x'"),
    'onboot is not checked': ("if conf.get('onboot', '0') != '0':", 'if False:'),
    'unknown keys are not checked': ("        if not ALLOWED_KEYS.fullmatch(key):\n            reasons", '        if False:\n            reasons'),
    'dangerous keys are not removed': ("    if remove:\n        modify", '    if False:\n        modify'),
    'passthrough disks are accepted': ("elif volume.startswith('/') or ':' not in volume:", 'elif False:'),
    'disk is attached writable': ("new_loop('--read-only', ", 'new_loop('),
    'disk is mounted writable': ("'ro,noload,", "'noload,"),
    'repair without an overlay': ("'no_optimize_extents', device], timeout=1800, check=False)\n    damage = judge",
                                  "'no_optimize_extents', loop], timeout=1800, check=False)\n    damage = judge"),
    'full overlay is ignored': ("if not re.search(r' snapshot \\d+/\\d+ ', text):", 'if False:'),
    'symlinks are followed': ("if not path.startswith(os.path.realpath(root) + '/'):", 'if False:'),
    'lock of a guest is ignored': ("if parse_conf(text).get('lock'):", 'if False:'),
    'vzdump is overlooked': ("{'vzdump', 'qmrestore',", "{'qmrestore',"),
    'unclear service counts as idle': ("busy.add(f'{name} (state unclear)')", 'pass'),
    'no second look before the restore': ('    if hard or waitable:\n        raise', '    if False:\n        raise'),
    'pool may fill up during the restore': ('if too_full(pool_usage()[storage]):\n            raise Failed(f\'{storage} is getting',
                                            "if False:\n            raise Failed(f'{storage} is getting"),
    'space is not checked': ('if data <= cfg.max_pool_percent and meta <= cfg.max_pool_percent:', 'if True:'),
    'no emergency stop': ('    if memory_available_mb() < HOST_MEMORY_EMERGENCY_MB:\n        raise Skipped(\'emergency',
                          "    if False:\n        raise Skipped('emergency"),
    'before/after comparison is ignored': ('                if alarms:', '                if False:'),
    'removes foreign folders': ("    if folder != STATE_DIR or", '    if False or'),
    'destroys a running copy': ("        raise Failed(f'copy {target} cannot be stopped and is left in place')", '        pass'),
    'devices are not released': ('    release_devices(target)\n    modify', '    modify'),
    'signal interrupts the cleanup': ('if state.signal and not state.cleaning:', 'if state.signal:'),
    'unfinished check script is accepted': ("values if values.pop('end', 0) == 1 else {}", "values if values.pop('end', 1) else {}"),
    'damage is forgotten when time is up': ('        problems += damages ', '        pass '),
    'skipped run clears the alarm': ("    if result['result'] == 'skipped':  ", '    if False:  '),
}


def survives(name):
    """True if all tests still pass although the rule is gone"""
    old, new = RULES[name]
    with open(f'{HERE}/../pve_restore_test.py') as f:
        text = f.read()
    with tempfile.TemporaryDirectory() as d:
        with open(f'{d}/mutant.py', 'w') as f:
            f.write(text.replace(old, new) if old else text)
        p = subprocess.run([sys.executable, f'{HERE}/test_restore_test.py', '-f'], capture_output=True,
                           env=dict(os.environ, MODULE_UNDER_TEST=f'{d}/mutant.py'))
    return p.returncode == 0


def main():
    names = [n for n in RULES if n.startswith('control') or not sys.argv[1:] or sys.argv[1] in n]
    with open(f'{HERE}/../pve_restore_test.py') as f:
        text = f.read()
    outdated = [n for n in names if RULES[n][0] and text.count(RULES[n][0]) != 1]
    if outdated:
        raise SystemExit(f'Patterns do not match the program any more, please adapt this file: {outdated}')
    bad = 0
    with concurrent.futures.ThreadPoolExecutor(max(1, (os.cpu_count() or 2) - 1)) as pool:
        for name, alive in zip(names, pool.map(survives, names)):
            ok = alive == name.startswith('control')
            bad += not ok
            print('ok    ' if ok else 'PROBLEM', name, flush=True)
    print(f'{len(names) - bad} of {len(names)} as expected')
    return int(bad > 0)


if __name__ == '__main__':
    sys.exit(main())
