#!/usr/bin/env python3
# Marcin Kowalik <mkowalik@agh.edu.pl>
# install.py - Planuje, instaluje i w razie błędu wycofuje zmiany modułów oraz konfiguracji hosta.
"""Plan, apply and roll back the M300 Classic host update."""
import argparse
import ast
import base64
import configparser
import datetime
import fnmatch
import glob
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import subprocess
import tempfile
import urllib.request

HERE = Path(__file__).resolve().parent
_profile_spec = importlib.util.spec_from_file_location('m300_update_profile', HERE / 'm300_profile.py')
profile = importlib.util.module_from_spec(_profile_spec)
_profile_spec.loader.exec_module(profile)
NAMES = ('m300_display.py', 'm300_display_stream.py', 'm300_display_oem.py',
         'm300_display_moon.json', 'm300_menu.py')
NAMES += ('m300_ui_m11_state.py', 'm300_mcu.py', 'm300_hardware.py',
          'm300_motion.py', 'm300_calibration.py', 'm300_native_motion.py',
          'm300_menu_ui.py', 'm300_lifecycle.py')
NAMES += ('m300_calibration_state.py', 'm300_leveling_state.py',
          'm300_leveling_ui.py', 'm300_procedures.py', 'm300_oem_graphics.py',
          'm300_material_ui_state.py', 'm300_ui_labels.py')
NAMES += ('m300_leveling_oem.py', 'm300_leveling_oem_131.json',
          'm300_oem_sprites_131.json', 'm300_oled.py',
          'm300_oled_transport.py', 'm300_oled_render.py', 'm300_oled_preview.py')
NAMES += ('m300_filament.py', 'm300_filament_state.py')
NAMES += ('m300_native_service.py', 'm300_maintenance.py',
          'm300_native_maintenance.py', 'm300_oem_procedure_ui.py')
NAMES += ('m300_settings.py', 'm300_settings_ui.py', 'm300_browser.py', 'm300_browser_state.py', 'm300_job.py')
NAMES += ('m300_runtime.py', 'm300_counter_sync.py', 'm300_oled_idle.py')
NAMES += ('m300_fans.py', 'm300_native_fans.py', 'm300_thermal.py', 'm300_maintenance_ui.py')
NAMES += ('m300_native_probe.py', 'm300_native_z.py', 'm300_stock_geometry.py', 'm300_nvm.py')
NAMES += ('m300_pad_mesh.py', 'm300_status_footer.py', 'm300_klipper_status.py')
NAMES += ('m300_models.py', 'm300_sd.py', 'm300_fat.py', 'm300_binary.py',
          'm300_zcode.py', 'm300_job_sd.py')
NAMES += ('m300_print_ui.py', 'm300_print_hold.py', 'm300_print_control.py', 'm300_job_state.py', 'm300_resources.py')
NAMES += ('m300_activity_graphics.py', 'm300_cartesian_graphics.py', 'm300_klipper_logo.py', 'm300_activity_sprites.json')
NAMES += ('m300_menu_sprites.json', 'm300_temperature_policy.py', 'm300_release.py')
NAMES += ('m300_errors.py', 'm300_error_codes.py', 'm300_error_codes.json')
NAMES += ('m300_mcu_temperature.py', 'm300_lll_policy.py', 'm300_lll_local.py', 'm300_lll_bridge.py')
LLL_OPTIONAL_CONFIGS = ('m300_lll_common.cfg', 'm300_lll_buffer.cfg', 'm300_mdm.cfg')
CONFIG_FILES = ('klipper_calibration.cfg', 'm300_operations.cfg')


def digest(data):
    return hashlib.sha256(data).hexdigest()


def verify():
    manifest = json.loads((HERE / 'MANIFEST.json').read_text())
    for rel, expected in manifest.items():
        p = HERE / rel
        if not p.is_file() or digest(p.read_bytes()) != expected:
            raise ValueError('Package integrity mismatch: ' + rel)
    return len(manifest)


def package_version():
    release = ast.parse((HERE / 'payload/m300_release.py').read_text())
    for node in release.body:
        if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == 'VERSION'
                                                 for target in node.targets):
            version = ast.literal_eval(node.value)
            if isinstance(version, str) and version:
                return version
    raise ValueError('Missing host release version in the verified package')


def check_api(root):
    for rel, cls, methods in (
        ('klippy/extras/m300_oled_transport.py', 'OledStream',
         {'step', 'ack', 'start', 'stop', 'request'}),
        ('klippy/extras/m300_oled_transport.py', 'FastOledStream',
         {'step', 'ack', 'next_wakeup'}),
        ('klippy/extras/m300_oled.py', 'M300OLED', {'_panel', '_tick', '_send_one'}),
        ('klippy/extras/m300_oled_render.py', 'Frame',
         {'text', 'original_sprite', 'wire_bytes'}),
        ('klippy/extras/virtual_sdcard.py', 'VirtualSD',
         {'do_resume', '_reset_file', 'work_handler'}),
        ('klippy/webhooks.py', 'WebHooks', {'register_endpoint'}),
        ('klippy/mcu.py', 'MCURestartHelper', {'_check_restart'})):
        p = root / rel
        tree = ast.parse(p.read_text())
        node = next((n for n in tree.body
                     if isinstance(n, ast.ClassDef) and n.name == cls), None)
        if node is None or not methods <= {
                n.name for n in node.body if isinstance(n, ast.FunctionDef)}:
            raise ValueError('Unsupported host API: ' + rel)
    oled = (root / 'klippy/extras/m300_oled.py').read_text()
    wh = (root / 'klippy/webhooks.py').read_text()
    if "m300:panel" not in oled or '_endpoints' not in wh:
        raise ValueError('Missing M300 panel / Klipper API capability')
    ui = (root / 'klippy/extras/m300_ui_m11_state.py').read_text()
    # The old motion/menu modules are replaced atomically below. R15.3 has
    # no HOMING_UI_ABI; its exact known hashes, not a newer API marker, govern
    # upgrade eligibility. Keep checking the presentation API actually used.
    if 'def require_rows(' not in ui:
        raise ValueError('M300 M11 presentation support required')


def validate_settings(data):
    parser = configparser.ConfigParser(inline_comment_prefixes=('#', ';'))
    parser.read_string(data.decode())
    if parser.sections() != ['m300_display']:
        raise ValueError('m300_display.cfg must only contain [m300_display]')
    section = parser['m300_display']
    if set(section) - {'timeout', 'normal_contrast', 'dim_contrast', 'notice_seconds', 'sleep_timeout'}:
        raise ValueError('Unknown display setting')
    timeout = section.getfloat('timeout', 300)
    sleep_timeout = section.getfloat('sleep_timeout', timeout)
    normal = section.getint('normal_contrast', 159)
    dim = section.getint('dim_contrast', 32)
    notice = section.getfloat('notice_seconds', 10)
    if not (5 <= timeout <= sleep_timeout <= 86400 and 1 <= dim <= normal <= 159 and 1 <= notice <= 60):
        raise ValueError('Invalid display timeout/contrast')


def already_included(config, settings, *, read_text=Path.read_text):
    seen, pending, included = set(), [config], False
    while pending:
        path = pending.pop().resolve()
        if path in seen or path == settings.resolve():
            continue
        seen.add(path)
        text = read_text(path)
        if re.search(r'(?mi)^\s*\[m300_display\]\s*$', text):
            raise ValueError('Existing inline [m300_display]: ' + str(path))
        for pattern in re.findall(r'(?mi)^\s*\[include\s+([^\]]+)\]', text):
            absolute = str((path.parent / pattern.strip()).resolve())
            if fnmatch.fnmatchcase(str(settings.resolve()), absolute):
                included = True
            pending.extend(Path(p) for p in glob.glob(absolute)
                           if Path(p).is_file())
    return included


def preserve_active_config(desired, config, original_tree, *, qualified_first_print_z=False):
    """Protect installed Z and heater verification across include migrations.

    Inspect only the active *planned* include graph, including files that will
    be created on apply. Never modify calibration SAVE_CONFIG data or backups.
    """
    planned = {}
    pending = [config.resolve()]
    while pending:
        path = pending.pop()
        if path in planned:
            continue
        if len(planned) >= 128 or not path.is_relative_to(config.parent):
            raise ValueError('Invalid planned configuration include: ' + str(path))
        data = desired.get(path)
        if data is None:
            data = original_tree[path].encode() if path in original_tree else path.read_bytes()
        planned[path] = data.decode()
        for section, _ in profile.blocks(planned[path])[1]:
            if not section.lower().startswith('include '):
                continue
            pattern = str((path.parent / section[8:].strip()).expanduser().resolve())
            matches = {Path(p).resolve() for p in glob.glob(pattern)}
            matches.update(p for p in desired if fnmatch.fnmatchcase(str(p), pattern))
            if not matches and not any(c in pattern for c in '*?['):
                raise ValueError('Missing planned configuration include: ' + pattern)
            pending.extend(sorted(matches))

    def locate(tree, section):
        entries = [(p, b) for p, t in tree.items() for n, b in profile.blocks(t)[1]
                   if n.lower() == section]
        if len(entries) > 1:
            raise ValueError('Ambiguous active configuration section: ' + section)
        return entries[0] if entries else (None, '')

    def set_value(section, key, value):
        path, block = locate(planned, section)
        if path is None:
            raise ValueError('Update would remove active section: ' + section)
        prefix, chunks, saved = profile.blocks(planned[path])
        planned[path] = prefix + ''.join(
            profile.set_option(b, key, value) if n.lower() == section else b
            for n, b in chunks) + saved
        desired[path] = planned[path].encode()

    def number(value, label):
        try:
            result = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError('Invalid numeric configuration: ' + label) from exc
        if not math.isfinite(result):
            raise ValueError('Invalid numeric configuration: ' + label)
        return result

    # Preserve explicitly installed verification settings, not a global ten
    # minute default: other printers may heat normally and need faster checks.
    protected = {s: ('check_gain_time', 'heating_gain', 'hysteresis', 'max_error')
                 for s in ('verify_heater heater_bed', 'verify_heater extruder')}
    if not qualified_first_print_z:
        protected.update({'stepper_z': ('position_min',),
                          'm300_calibration': ('safe_z', 'probe_search_margin')})
    for section, keys in protected.items():
        _, previous = locate(original_tree, section)
        for key in keys:
            old = profile.option(previous, key)
            if old is not None:
                _, after = locate(planned, section)
                new = profile.option(after, key)
                if new is None or number(old, section+'.'+key) != number(new, section+'.'+key):
                    set_value(section, key, old)

    _, z = locate(planned, 'stepper_z')
    _, cal = locate(planned, 'm300_calibration')
    _, motion = locate(planned, 'm300_motion')
    _, mcu = locate(planned, 'm300_mcu')
    native = (profile.option(motion, 'mode', '').lower() == 'native' or
              profile.option(mcu, 'native_control', '').lower() in ('true', '1', 'yes', 'on'))
    if not (z and cal and native):
        return
    z_min = number(profile.option(z, 'position_min', '0'), 'stepper_z.position_min')
    safe_z = number(profile.option(cal, 'safe_z'), 'm300_calibration.safe_z')
    margin = number(profile.option(cal, 'probe_search_margin'), 'm300_calibration.probe_search_margin')
    approach = number(profile.option(cal, 'approach_distance'), 'm300_calibration.approach_distance')
    # Match the native calibration connect check; do not change Z travel limits.
    required = max(safe_z + margin, safe_z + margin - z_min)
    if not qualified_first_print_z:
        _, previous = locate(original_tree, 'm300_calibration')
        old = profile.option(previous, 'approach_distance')
        if old is not None:
            required = max(required, number(old, 'm300_calibration.approach_distance'))
    if approach < required:
        # Only auto-correct the known, qualified -0.5 mm profile; other
        # geometries must be reviewed rather than silently extending probing.
        if (z_min, safe_z, margin, required) != (-0.5, 5., 1., 6.5):
            raise ValueError('M300 calibration approach_distance must cover safe_z plus '
                             'probe search margin and position_min; review geometry')
        set_value('m300_calibration', 'approach_distance', '6.5')


def plan(root, config, *, organize_config=False, thermal_305105=False, qualified_first_print_z=False):
    root, config = root.resolve(), config.resolve()
    check_api(root)
    if not config.is_file():
        raise ValueError('Missing printer.cfg: ' + str(config))
    extras = root / 'klippy/extras'
    desired = {extras / name: (HERE / 'payload' / name).read_bytes()
               for name in NAMES}
    before = {}

    def snapshot(path):
        if path not in before:
            before[path] = path.read_bytes() if path.exists() else None
        return before[path]

    def read_config(path):
        data = snapshot(path)
        if data is None:
            raise ValueError('Missing configuration file: ' + str(path))
        return data.decode().replace('\r\n', '\n').replace('\r', '\n')

    baselines = json.loads((HERE / 'SUPPORTED_BASELINES.json').read_text())
    for p, data in desired.items():
        installed = snapshot(p)
        if p.name == 'm300_menu.py' and installed is None:
            raise ValueError('An installed native M300 menu is required')
        if installed is not None and installed != data:
            installed_sha256 = digest(installed)
            if installed_sha256 not in baselines.get(p.name, []):
                raise ValueError(
                    'Existing unknown M300 runtime module: %s (SHA-256: %s). '
                    'Refusing to overwrite unverified local changes.' %
                    (p, installed_sha256))
    parser = root / 'klippy/gcode.py'
    parser_data = (HERE / 'core/gcode.py').read_bytes()
    original = snapshot(parser)
    if original != parser_data and (original is None or digest(original) not in (
            'a2bcd6949b4263f608eaa71ba1cdfb713553542b7b90de739241b624f06415ae',
            *baselines.get('gcode.py', []))):
        raise ValueError('Unrecognized Klipper G-code parser: ' + str(parser))
    desired[parser] = parser_data
    settings = config.parent / 'm300_display.cfg'
    settings_data = snapshot(settings)
    if settings_data is None:
        settings_data = (HERE / 'payload/m300_display.cfg').read_bytes()
    validate_settings(settings_data)
    desired[settings] = settings_data
    for name in LLL_OPTIONAL_CONFIGS:
        target = config.parent / name
        if snapshot(target) is None:
            desired[target] = (HERE / 'payload' / name).read_bytes()
    tree = profile.read_tree(config, read_text=read_config)
    if qualified_first_print_z:
        import m300_first_print_config
        m300_first_print_config.validate_tree(tree)
    test_config = (HERE / 'legacy/m300_tests.cfg').read_text()
    stock_xy = dict(profile.blocks(test_config)[1])['gcode_macro TEST_ZORTRAX_XY']
    for path, text in tree.items():
        if not path.is_relative_to(config.parent):
            raise ValueError('Configuration include outside printer config directory: ' + str(path))
        desired[path] = profile.convert_text(text, stock_xy).encode()
    # Abort before applying anything if a user already defined the new name.
    seen_macros = {}
    for path in tree:
        for name, _ in profile.blocks(desired[path].decode())[1]:
            key = name.upper()
            if key.startswith('GCODE_MACRO M300_') and key[17:] in profile.PUBLIC_MACROS:
                if key in seen_macros:
                    raise ValueError('Conflicting macro %s in %s and %s' % (key, seen_macros[key], path))
                seen_macros[key] = path
    existing = {name.lower() for path in tree for name, _ in
                profile.blocks(desired[path].decode())[1]}
    additions = []
    for name in CONFIG_FILES:
        target = config.parent / name
        if target not in desired:
            if snapshot(target) is not None:
                desired[target] = profile.convert_text(read_config(target), stock_xy).encode()
            else:
                text = profile.missing_macros((HERE / 'payload' / name).read_text(), existing)
                desired[target] = profile.convert_text(text).encode()
        existing.update(n.lower() for n, _ in profile.blocks(desired[target].decode())[1])
        extra = profile.convert_text(
            profile.missing_macros((HERE / 'payload' / name).read_text(), existing))
        if profile.blocks(extra)[1]:
            desired[target] += ('\n' + extra).encode()
            existing.update(n.lower() for n, _ in profile.blocks(extra)[1])
        if not any(fnmatch.fnmatchcase(str(target), str((path.parent / section[8:].strip()).resolve()))
                   for path, content in tree.items()
                   for section, _ in profile.blocks(content)[1]
                   if section.lower().startswith('include ')):
            additions.append('[include ' + name + ']\n')
    text = desired[config].decode()
    if 'm300_lll_common.cfg' not in text and 'm300_lll_buffer.cfg' not in text and 'm300_mdm.cfg' not in text:
        additions.append('# Optional LLL PLUS and MDM: enable only after qualification\n'
                         '# [include m300_lll_common.cfg]\n'
                         '# [include m300_lll_buffer.cfg]\n'
                         '# [include m300_mdm.cfg]\n')
    if not already_included(config, settings, read_text=read_config):
        additions.append('[include m300_display.cfg]\n')
    if 'm300_motion' in existing and 'idle_timeout' not in existing:
        additions.append('\n[idle_timeout]\n' + profile.IDLE_GCODE)
    if 'verify_heater extruder' not in existing:
        additions.append(profile.EXTRUDER_VERIFY)
    if additions:
        addition = '\n# M300 Classic host configuration\n' + ''.join(additions) + '\n'
        marker = re.search(r'(?m)^#\*#.*SAVE_CONFIG', text)
        at = marker.start() if marker else len(text)
        text = text[:at] + addition + text[at:]
    desired[config] = text.encode()
    # Canonical services own their parameters; remove only known identical or
    # empty historical declarations in the operations include.
    from m300_optional_config import clean_operations
    service_cfg = config.parent/'m300_services.cfg'
    operations_cfg = config.parent/'m300_operations.cfg'
    if service_cfg in desired and operations_cfg in desired:
        desired[operations_cfg], _ = clean_operations(desired[service_cfg], desired[operations_cfg])
    import m300_rc_ui
    m300_rc_ui.apply_to_plan(desired, config)
    if organize_config:
        active = {p: desired[p].decode() for p in tree}
        # Newly added canonical macro files are already referenced by the
        # planned root, but need not exist on disk until the atomic apply.
        for name in (*CONFIG_FILES, 'm300_display.cfg'):
            p = config.parent/name
            if p in desired:
                active[p] = desired[p].decode()
        organized, _ = profile.organize_tree(active, config)
        desired.update({p: text.encode() for p, text in organized.items()})
        moonraker = config.parent/'moonraker.conf'
        if moonraker.exists():
            if not moonraker.resolve().is_relative_to(config.parent):
                raise ValueError('Moonraker configuration must be inside the config directory to organize it')
            unused = not any(p.name == 'fluidd.cfg' for p in tree)
            updated, _ = profile.organize_moonraker(read_config(moonraker), fluidd_config_unused=unused)
            desired[moonraker] = updated.encode()
    import m300_thermal_config
    if thermal_305105:
        m300_thermal_config.apply_to_plan(desired, config, tree)
    if qualified_first_print_z:
        m300_first_print_config.apply_to_plan(desired, config, tree)
    preserve_active_config(desired, config, tree, qualified_first_print_z=qualified_first_print_z)
    changes = []
    for path, data in desired.items():
        installed = snapshot(path)
        if installed != data:
            changes.append((path, installed, data))
    return changes


def atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = (path.stat().st_mode & 0o777) if path.exists() else 0o644
    fd, name = tempfile.mkstemp(prefix='.' + path.name + '.', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(name, mode)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def apply(root, config, changes):
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    folder = root / ('host_r16_backup_' + stamp)
    folder.mkdir(mode=0o700)
    receipt = folder / 'RECEIPT.json'
    doc = {'root': str(root.resolve()), 'config': str(config.resolve()),
           'state': 'PREPARED', 'changes': []}
    for p, old, new in changes:
        doc['changes'].append({
            'path': str(p), 'before': base64.b64encode(old).decode()
            if old is not None else None, 'after_sha256': digest(new)})
    receipt.write_text(json.dumps(doc, indent=2) + '\n')
    os.chmod(receipt, 0o600)
    written = []
    try:
        for p, old, new in changes:
            current = p.read_bytes() if p.exists() else None
            if current != old:
                raise ValueError('File changed since plan: ' + str(p))
            atomic_write(p, new)
            written.append((p, old))
    except BaseException:
        for p, old in reversed(written):
            if old is None:
                p.unlink()
            else:
                atomic_write(p, old)
        doc['state'] = 'ROLLED_BACK'
        receipt.write_text(json.dumps(doc, indent=2) + '\n')
        raise
    doc['state'] = 'APPLIED'
    receipt.write_text(json.dumps(doc, indent=2) + '\n')
    return receipt


def rollback(receipt, root, config):
    doc = json.loads(receipt.read_text())
    if doc['root'] != str(root.resolve()) or doc['config'] != str(config.resolve()):
        raise ValueError('Receipt does not match installation paths')
    allowed = {root.resolve() / 'klippy/extras' / name for name in NAMES}
    allowed |= {Path(row['path']).resolve() for row in doc['changes']
                if Path(row['path']).suffix == '.cfg'
                and Path(row['path']).resolve().is_relative_to(config.parent.resolve())}
    allowed.add(config.parent.resolve()/'moonraker.conf')
    allowed.add(root.resolve()/'klippy/gcode.py')
    entries = []
    for row in doc['changes']:
        p = Path(row['path'])
        if p.resolve() not in allowed:
            raise ValueError('Receipt contains unexpected path')
        before = base64.b64decode(row['before']) if row['before'] is not None else None
        current = p.read_bytes() if p.exists() else None
        if current == before:
            continue
        if current is None or digest(current) != row['after_sha256']:
            raise ValueError('Refusing to replace subsequently edited file: ' + str(p))
        entries.append((p, before))
    for p, before in reversed(entries):
        if before is None:
            p.unlink()
        else:
            atomic_write(p, before)
    return len(entries)


def stopped():
    result = subprocess.run(['systemctl', 'is-active', 'klipper.service'],
                            capture_output=True, text=True)
    if result.stdout.strip() not in ('inactive', 'failed'):
        raise ValueError('Stop klipper.service before apply or rollback')


def paths(args):
    info = {}
    if args.root is None or args.config is None:
        try:
            with urllib.request.urlopen(
                    'http://127.0.0.1:7125/printer/info', timeout=3) as response:
                info = json.load(response).get('result', {})
        except Exception:
            pass
    home = Path.home()
    root = args.root or Path(info.get('klipper_path',
                  str(home / 'm300-test01-0.13.2/klipper')))
    config = args.config or Path(info.get('config_file',
                                         str(home / 'printer_data/config/printer.cfg')))
    return root.resolve(), config.resolve()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path)
    parser.add_argument('--config', type=Path)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--organize-config', action='store_true',
                        help='Separate thermal tables and procedure settings; preserve hardware values and PID')
    parser.add_argument('--qualified-first-print-z', action='store_true',
                        help='Apply user-qualified -0.5/6.5 M07 geometry and 2 mm contact clearance; requires verified mechanical space')
    parser.add_argument('--rollback', type=Path)
    args = parser.parse_args()
    try:
        verify()
        root, config = paths(args)
        if args.rollback:
            stopped()
            print(json.dumps({'status': 'ROLLED_BACK_M300_HOST',
                              'files': rollback(args.rollback, root, config)}))
            return
        changes = plan(root, config, organize_config=args.organize_config, thermal_305105=True,
                       qualified_first_print_z=args.qualified_first_print_z)
        result = {'status': 'PLAN_M300_HOST' if changes else 'ALREADY_M300_HOST',
                  'host_update': package_version(),
                  'target_limits': {'extruder': 305, 'heater_bed': 105},
                  'sensor_shutdown_limits': {'extruder': 310, 'heater_bed': 120},
                  'hardware_validation': 'USER_REPORTED_2026-11-11',
                  'organize_config': args.organize_config,
                  'qualified_first_print_z': args.qualified_first_print_z,
                  'root': str(root), 'config': str(config),
                  'files_changed': len(changes), 'files': [str(p) for p, _, _ in changes],
                  'MCU_changed': False, 'factory_Z_requires_MCU_R14_5': True,
                  'native_control_changed': True, 'z_homing_temperature': 180,
                  'xy_velocity_profile': 300,
                  'calibration_temperature': 260, 'filament_temperature': 240,
                  'service_started': False}
        if args.apply and changes:
            stopped()
            result['receipt'] = str(apply(root, config, changes))
            result['status'] = 'INSTALLED_M300_HOST'
        print(json.dumps(result, indent=2))
    except Exception as exc:
        parser.exit(1, 'REFUSED: ' + str(exc) + '\n')


if __name__ == '__main__':
    main()
