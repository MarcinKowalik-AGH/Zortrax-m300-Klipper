#!/usr/bin/env python3
"""M300 Classic config-only thermal gain-window hotfix; no heater commands."""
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

BED_WINDOW = 600
EXTRUDER_WINDOW = 40
HEADER = re.compile(r'^\s*\[([^\]]+)\]\s*(?:[#;].*)?$')
OPTION = re.compile(r'^(\s*check_gain_time\s*[:=]\s*)([^#;\r\n]*?)(\s*(?:[#;].*)?)$', re.I)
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


def plan(root):
    root, files, sections = load_configs(root)
    for key in ('m300_mcu', 'm300_temperature_policy', 'heater_bed', 'extruder'):
        if key not in sections:
            raise ValueError(f'Not a recognized M300 Classic configuration: missing [{key}]')
    def check_options(section, expected):
        if len(sections[section]) != 1:
            raise ValueError(f'Ambiguous section [{section}]')
        p, i, stop = sections[section][0]
        block = ''.join(files[p][1][i+1:stop])
        for option, value in expected.items():
            if not re.search(rf'(?m)^\s*{option}\s*[:=]\s*{re.escape(value)}\s*(?:[#;].*)?$', block):
                raise ValueError(f'Unexpected [{section}] {option}; review manually')
    check_options('heater_bed', {'heater_pin':'PC9', 'sensor_pin':'PB0'})
    check_options('extruder', {'heater_pin':'PC8', 'sensor_pin':'PB1'})
    check_options('m300_temperature_policy', {'bed_target_max':'105'})
    changes = {p: list(lines) for p, (_, lines) in files.items()}
    edits = {}
    additions = []
    def set_window(section, seconds, preserve_existing):
        records = sections.get(section, [])
        if len(records) > 1:
            raise ValueError(f'Duplicate [{section}]; review manually')
        if not records:
            additions.append((section, seconds))
            return
        p, start, stop = records[0]
        if preserve_existing:
            return
        found = [(i, OPTION.fullmatch(line.rstrip('\r\n'))) for i, line in enumerate(files[p][1]) if start<i<stop]
        opts = [(i,m) for i,m in found if m]
        if len(opts) > 1:
            raise ValueError(f'Duplicate check_gain_time in [{section}]')
        if opts:
            i,m = opts[0]
            old = m.group(2).strip()
            try:
                old_value = float(old)
            except ValueError:
                raise ValueError(f'Invalid check_gain_time: {old}')
            if old_value == seconds:
                return
            if old_value > seconds:
                raise ValueError(f'Existing {section} window {old_value:g} exceeds requested {seconds}; review manually')
            line = files[p][1][i]
            newline = '\r\n' if line.endswith('\r\n') else '\n' if line.endswith('\n') else ''
            edits.setdefault(p, []).append((i,i+1,[m.group(1)+str(seconds)+m.group(3)+newline]))
        else:
            nl = '\r\n' if b'\r\n' in files[p][0] else '\n'
            header = files[p][1][start]
            extra = '' if header.endswith(('\n','\r')) else nl
            edits.setdefault(p, []).append((start+1,start+1,[extra+f'check_gain_time: {seconds}'+nl]))
    set_window('verify_heater heater_bed', BED_WINDOW, False)
    # Restore the already published R16.17 default only when absent; never replace custom extruder settings.
    set_window('verify_heater extruder', EXTRUDER_WINDOW, True)
    if additions:
        lines = files[root][1]
        at = next((i for i,l in enumerate(lines) if SAVE.match(l)),len(lines))
        nl = '\r\n' if b'\r\n' in files[root][0] else '\n'
        block = nl
        for section, seconds in additions:
            block += f'[{section}]{nl}check_gain_time: {seconds}{nl}{nl}'
        edits.setdefault(root, []).append((at,at,[block]))
    for p, updates in edits.items():
        for a,b,lines in sorted(updates,key=lambda x:x[0], reverse=True):
            changes[p][a:b] = lines
    return {p:(files[p][0], ''.join(lines).encode('utf-8')) for p,lines in changes.items() if files[p][0] != ''.join(lines).encode('utf-8')}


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
        backup = path.with_name(path.name+'.pre-bed-gain-'+stamp+'.bak')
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
        print('PASS: saved and verified. Do not start a print until supervised thermal checks pass. Use FIRMWARE_RESTART when safe.')
        return 0
    except (OSError,ValueError,KeyError,UnicodeError) as e:
        print('ABORT:',e,file=sys.stderr);return 1

if __name__=='__main__': raise SystemExit(main())
