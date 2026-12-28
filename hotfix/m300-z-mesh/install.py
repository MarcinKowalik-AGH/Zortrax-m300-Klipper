#!/usr/bin/env python3
"""M300 Classic config-only Z mesh travel hotfix; no movement or heater commands."""
import argparse
import datetime
import difflib
import glob
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import urllib.request

Z_MIN = -0.5
HEADER = re.compile(r'^\s*\[([^\]]+)\]\s*(?:[#;].*)?$')
OPTION = re.compile(r'^(\s*position_min\s*[:=]\s*)([^#;\r\n]*?)(\s*(?:[#;].*)?)$', re.I)
SAVE = re.compile(r'^\s*#\*#.*SAVE_CONFIG')


def load_configs(root):
    root = root.resolve(strict=True)
    files, sections, visited, stack = {}, {}, set(), set()
    def visit(path):
        path = path.resolve(strict=True)
        if path in stack:
            raise ValueError(f'Include cycle: {path}')
        if path in visited:
            raise ValueError(f'Repeated include: {path}')
        if not path.is_relative_to(root.parent):
            raise ValueError(f'Include outside config directory: {path}; review manually')
        visited.add(path)
        stack.add(path)
        raw = path.read_bytes()
        lines = raw.decode('utf-8').splitlines(keepends=True)
        files[path] = (raw, lines)
        starts = []
        end = len(lines)
        for i, line in enumerate(lines):
            if SAVE.match(line):
                end = i
                break
            m = HEADER.match(line.rstrip('\r\n'))
            if m:
                starts.append((i, m.group(1).strip()))
        for n, (i, section) in enumerate(starts):
            stop = starts[n+1][0] if n+1 < len(starts) else end
            if section.startswith('include '):
                pattern = section[8:].strip()
                matches = sorted(glob.glob(str(path.parent / pattern)))
                if not matches and not glob.has_magic(pattern):
                    raise ValueError(f'Include not found: {pattern}')
                for name in matches:
                    visit(Path(name))
            else:
                sections.setdefault(section, []).append((path, i, stop))
        stack.remove(path)
    visit(root)
    return root, files, sections


def section_block(files, sections, key):
    found = sections.get(key, [])
    if len(found) != 1:
        raise ValueError(f'Expected exactly one [{key}] section')
    path, start, stop = found[0]
    return path, start, stop, ''.join(files[path][1][start+1:stop])


def require_option(block, key, value):
    pattern = rf'(?m)^[ \t]*{re.escape(key)}[ \t]*[:=][ \t]*([^#;\r\n]+)'
    values = [v.strip() for v in re.findall(pattern, block)]
    if len(values) != 1:
        raise ValueError(f'Expected unique {key}; unfamiliar configuration')
    actual = values[0]
    try:
        matches = float(actual) == float(value)
    except ValueError:
        matches = actual == value
    if not matches:
        raise ValueError(f'Expected {key}: {value}; unfamiliar configuration')


def plan(root):
    root, files, sections = load_configs(root)
    for key in ('m300_mcu', 'm300_temperature_policy', 'm300_pad_mesh'):
        section_block(files, sections, key)
    _, _, _, motion = section_block(files, sections, 'm300_motion')
    require_option(motion, 'mode', 'native')
    _, _, _, probe = section_block(files, sections, 'probe')
    require_option(probe, 'z_offset', '0')
    path, start, stop, block = section_block(files, sections, 'stepper_z')
    require_option(block, 'step_pin', 'PB7')
    require_option(block, 'endstop_pin', 'probe:z_virtual_endstop')
    require_option(block, 'position_max', '300')
    _, _, _, calibration = section_block(files, sections, 'm300_calibration')
    require_option(calibration, 'safe_z', '5')
    require_option(calibration, 'probe_search_margin', '1')
    # The current native G28 has been working with 5 mm release. Retain it;
    # do not reapply the historical 2 mm release option just to fix printing.
    # Guard against SAVE_CONFIG shadowing either changed option.
    for pp,(raw,_) in files.items():
        section = None
        for l in raw.decode('utf-8').splitlines():
            if not l.startswith('#*#'):
                continue
            decoded = l[3:].strip()
            header = HEADER.fullmatch(decoded)
            if header:
                section = header.group(1).strip()
            if ((section == 'stepper_z' and re.match(r'^position_min\s*[:=]', decoded, re.I)) or
                    (section == 'm300_calibration' and re.match(r'^approach_distance\s*[:=]', decoded, re.I))):
                raise ValueError(f'SAVE_CONFIG conflicts with qualified Z option in {pp}')
    changes = {pp:list(lines) for pp,(_,lines) in files.items()}
    for key, option, baseline, target in [('stepper_z','position_min',0.,Z_MIN),
                                          ('m300_calibration','approach_distance',6.,6.5)]:
        pp, start, stop, block = section_block(files, sections, key)
        regex = re.compile(r'^(\s*'+re.escape(option)+r'\s*[:=]\s*)([^#;\r\n]*?)(\s*(?:[#;].*)?)$', re.I)
        opts = [(k,match) for k, line in enumerate(files[pp][1]) if start<k<stop
                and (match:=regex.fullmatch(line.rstrip('\r\n')))]
        if len(opts) != 1:
            raise ValueError(f'Expected exactly one [{key}] {option}')
        index, match = opts[0]
        old_value = float(match.group(2).strip())
        if old_value == target:
            continue
        if old_value != baseline:
            raise ValueError(f'Existing {option} {old_value:g} is a custom value; review manually')
        old_line = changes[pp][index]
        newline = '\r\n' if old_line.endswith('\r\n') else '\n' if old_line.endswith('\n') else ''
        changes[pp][index] = match.group(1)+str(target)+match.group(3)+newline
    return {pp:(files[pp][0], ''.join(lines).encode('utf-8')) for pp,lines in changes.items()
            if files[pp][0] != ''.join(lines).encode('utf-8')}


def idle_check(url):
    endpoint = url.rstrip('/') + '/printer/objects/query?heater_bed&extruder&print_stats&webhooks'
    with urllib.request.urlopen(endpoint, timeout=5) as response:
        status = json.load(response)['result']['status']
    state = status['webhooks']['state']
    job = status['print_stats']['state']
    if state not in ('ready','shutdown') or job in ('printing','paused') or any(float(status[x]['target']) != 0 for x in ('heater_bed','extruder')):
        raise ValueError(f'Printer is not idle with zero heater targets: state={state}, job={job}')
    print(f'Idle check OK: {state}, {job}, both heater targets zero.')


def atomic_replace(path, data):
    fd, name = tempfile.mkstemp(prefix='.'+path.name+'.', dir=path.parent)
    try:
        with os.fdopen(fd,'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        shutil.copystat(path,name)
        os.replace(name,path)
    finally:
        if os.path.exists(name): os.unlink(name)


def apply(changes):
    # Save all originals first; rollback any completed replacements on failure.
    stamp = datetime.datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    backups, completed = {}, []
    for path,(old,new) in changes.items():
        if path.read_bytes()!=old:
            raise ValueError(f'Config changed since planning: {path}')
        backup = path.with_name(path.name+'.pre-z-mesh-'+stamp+'.bak')
        with backup.open('xb') as f: f.write(old)
        shutil.copystat(path,backup)
        backups[path] = backup
        print('Backup:', backup)
    try:
        for path,(old,new) in changes.items():
            if path.read_bytes()!=old:
                raise ValueError(f'Config changed since backup: {path}')
            atomic_replace(path,new)
            completed.append(path)
        for path,(old,new) in changes.items():
            if path.read_bytes()!=new:
                raise ValueError(f'Verification failed: {path}')
    except Exception:
        for path in reversed(completed): atomic_replace(path,changes[path][0])
        raise


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',type=Path,default=Path.home()/'printer_data/config/printer.cfg')
    parser.add_argument('--moonraker',default='http://127.0.0.1:7125')
    parser.add_argument('--apply',action='store_true',help='write only while printer is idle; does not restart')
    args=parser.parse_args()
    try:
        changes=plan(args.config)
        if not changes:
            print('PASS: no change necessary.');return 0
        for path,(old,new) in changes.items():
            sys.stdout.writelines(difflib.unified_diff(old.decode().splitlines(True),new.decode().splitlines(True),str(path),str(path)+' (hotfix)'))
        if not args.apply:
            print('\nDRY RUN: no files changed. Run again with --apply after checking the diff.');return 0
        idle_check(args.moonraker)
        apply(changes)
        print('PASS: saved and verified. Use FIRMWARE_RESTART when safe. Verify Z homing and first-layer clearance under supervision before printing.')
        return 0
    except (OSError,ValueError,KeyError,UnicodeError) as e:
        print('ABORT:',e,file=sys.stderr);return 1

if __name__=='__main__': raise SystemExit(main())
