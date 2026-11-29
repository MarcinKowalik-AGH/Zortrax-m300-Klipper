#!/usr/bin/env python3
# Marcin Kowalik <mkowalik@agh.edu.pl>
# package_release.py - Sprawdza zgodność wyników kompilacji i testów oraz składa pełne wydanie M300.
"""Validate actual compiled firmware and collect matching host artifacts."""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from urllib.parse import quote, unquote, urlsplit
import zipfile

from project import (ROOT, META, KIT, OWNER, digest, source_digest, fresh_directory,
                     manifest, stage_host_update)


REPOSITORY = 'https://github.com/MarcinKowalik-AGH/Zortrax-m300-Klipper'
GUIDE_LINK = re.compile(r'(!?\[[^\]\n]*\]\()([^\s)]+)')


def export_guide(source, output):
    # A moving deployment can contain additions beyond the immutable release
    # tag. Link to the exact source build, including its new optional guides.
    tag = os.environ.get('GITHUB_SHA') or META['distribution_version']

    def replace(match):
        target = match[2]
        url = urlsplit(target)
        if not url.path or url.scheme or url.netloc:
            return match[0]
        destination = (source.parent / unquote(url.path)).resolve()
        if not destination.is_relative_to(ROOT) or not destination.exists():
            raise ValueError(f'Missing guide link in {source.relative_to(ROOT)}: {target}')
        path = quote(destination.relative_to(ROOT).as_posix())
        kind = 'tree' if destination.is_dir() else 'blob'
        if match[1].startswith('!'):
            kind = 'raw'
        return match[1] + url._replace(
            path=f'{REPOSITORY}/{kind}/{tag}/{path}').geturl()

    output.write_text(GUIDE_LINK.sub(replace, source.read_text()))


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    obj = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(obj)
    return obj


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--build', type=Path, required=True)
    parser.add_argument('--fluidd', type=Path, help='Tested Fluidd build and its SHA256SUMS')
    args = parser.parse_args()
    build = args.build.resolve()
    report = json.loads((build / 'BUILD_REPORT.json').read_text())
    if (report['version'] != META['mcu_release'] or not report['full_arm_link']
            or not report['xy_step_timer']):
        raise ValueError('Wrong or incomplete ARM build')
    for name, expected in report['files'].items():
        if digest(build / name) != expected['sha256']:
            raise ValueError('Compiled file changed: ' + name)
    validation = json.loads((ROOT / '.ci/reports/VALIDATION.json').read_text())
    if (validation['status'] != 'PASS_M300_PUBLIC_SOFTWARE_CHECKS'
            or not validation['actual_klippy_fileoutput_executed']):
        raise ValueError('Complete validation is required before packaging')
    if validation['source_sha256'] != source_digest():
        raise ValueError('Source changed after validation')
    if validation['compiled_dictionary_sha256'] != digest(build / 'klipper.dict'):
        raise ValueError('Dictionary differs from the one exercised by real Klippy')
    release = fresh_directory(ROOT / 'dist/release')
    shutil.copy2(ROOT / META['overview_image'], release / 'M300_OVERVIEW.png')
    mcu = release / 'MCU'
    mcu.mkdir()
    for source in build.iterdir():
        if source.is_file() and source.suffix != '.log':
            shutil.copy2(source, mcu / source.name)
    m3b = module('m300_container', KIT / 'tools/test01_m3b.py')
    packed = m3b.pack((mcu / 'klipper.bin').read_bytes())
    (mcu / 'M300APP.M3B').write_bytes(packed)
    container = m3b.inspect(packed)
    (mcu / 'M3B_REPORT.json').write_text(json.dumps(container, indent=2) + '\n')
    with zipfile.ZipFile(mcu / 'M300_SD.zip', 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.write(mcu / 'M300APP.M3B', 'M300APP.M3B')
    stage = stage_host_update(ROOT / '.ci/release-host-update')
    host = release / 'M300_HOST'
    shutil.copytree(stage, host, ignore=shutil.ignore_patterns(
        OWNER, 'docs', 'tests', 'README_305_105_PL.md', '__pycache__', '*.pyc'))
    manifest(host)
    subprocess.run([sys.executable, '-B', 'VERIFY.py'], cwd=host, check=True)
    with zipfile.ZipFile(release / 'M300_HOST.zip', 'w', zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(host.rglob('*')):
            if path.is_file():
                archive.write(path, str(path.relative_to(release)))
    shutil.copytree(ROOT / 'host/klippy', release / 'HOST_SOURCE/klippy',
                    ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    shutil.copytree(ROOT / '.ci/reports', release / 'REPORTS',
                    ignore=shutil.ignore_patterns('timer-test', 'factory-test', 'factory-counter-test',
                                                  'sd-card-test', 'panel-test', '*.log'))
    shutil.copy2(ROOT / '.ci/reports/OLED_MENU_AUDIT.json', release / 'OLED_MENU_AUDIT.json')
    if (ROOT / '.ci/fileoutput/REPORT.json').exists():
        shutil.copy2(ROOT / '.ci/fileoutput/REPORT.json', release / 'REPORTS/KLIPPY_FILEOUTPUT.json')
    provenance = {'model': META['model'], 'upstream_commit': META['upstream_commit'],
        'mcu_release': META['mcu_release'], 'host_update': META['host_update'],
        'github_commit': os.environ.get('GITHUB_SHA', 'LOCAL_UNPUBLISHED'),
        'github_run_id': os.environ.get('GITHUB_RUN_ID'),
        'physical_hardware': False, 'flashed': False,
        'factory_Z_requires_MCU_factory_ABI': 1,
        'normal_motion': True, 'xy_step_timer': True, 'z_homing_temperature': 180,
        'xy_velocity_profile': 300, 'calibration_temperature': 260,
        'filament_temperature': 240, 'release_stage': 'VERIFIED'}
    provenance.update(hotend_cooling_on_temperature=META['hotend_cooling_on_temperature'],
                      hotend_cooling_off_temperature=META['hotend_cooling_off_temperature'])
    provenance['distribution_version'] = META['distribution_version']
    (release / 'BUILD_PROVENANCE.json').write_text(json.dumps(provenance, indent=2) + '\n')
    for language in ('en', 'pl'):
        for guide in ('INSTALL', 'FIRST_INSTALL'):
            export_guide(ROOT / 'docs' / language / (guide + '.md'),
                         release / (guide + '_' + language.upper() + '.md'))
    # Ship portable, fully patched host source, not x86 native binaries from CI.
    # Copy pristine + canonical overlay rather than the mutated FILEOUTPUT tree,
    # which contains explicitly gated CI-only helper modules.
    runtime = release/'KLIPPER_HOST'
    shutil.copytree(ROOT/'.ci/pristine', runtime, ignore=shutil.ignore_patterns(
        '.git', '.github', '.m300-build-owner.json', 'test',
        '__pycache__', '*.pyc', '*.so', '*.o', 'out', OWNER))
    shutil.copytree(ROOT/'host/klippy',runtime/'klippy',dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns('__pycache__','*.pyc'))
    if list((runtime/'klippy/extras').glob('m300_ci_*')):
        raise ValueError('CI-only helpers must never ship in the runtime')
    shutil.copy2(host/'core/gcode.py', runtime/'klippy/gcode.py')
    first=release/'FIRST_INSTALL';first.mkdir()
    for name in ('m300_classic_base.cfg','m300_classic_services.cfg','m300_classic_sensors.cfg'):
        shutil.copy2(ROOT/'host/config'/name,first/name)
    shutil.copy2(ROOT/'host/requirements-m300.txt',first/'requirements-m300.txt')
    shutil.copy2(ROOT/'host/config/m300_camera.conf',first/'m300_camera.conf')
    shutil.copy2(ROOT/'host/config/m300_host_temperature.cfg',first/'m300_host_temperature.cfg')
    shutil.copy2(ROOT/'host/config/m300_mcu_temperature.cfg',first/'m300_mcu_temperature.cfg')
    for name in ('m300_lll_common.cfg','m300_lll_buffer.cfg','m300_mdm.cfg'):
        shutil.copy2(ROOT/'host/config'/name,first/name)
    shutil.copytree(ROOT/'host/lll-sidecar',release/'LLL_SIDECAR')
    shutil.copy2(ROOT/'ci/read_host_temperatures.py',release/'read-host-temperatures.py')
    shutil.copy2(ROOT/'ci/install_camera.py',release/'install-camera.py')
    for language in ('en', 'pl'):
        export_guide(ROOT/'docs'/language/'CAMERA.md', release/('CAMERA_'+language.upper()+'.md'))
        export_guide(ROOT/'docs'/language/'HOST_TEMPERATURE.md',
                     release/('HOST_TEMPERATURE_'+language.upper()+'.md'))
        export_guide(ROOT/'docs'/language/'CONTACT_RECOVERY.md',
                     release/('CONTACT_RECOVERY_'+language.upper()+'.md'))
        export_guide(ROOT/'docs'/language/'OLED_MENU_AUDIT.md',
                     release/('OLED_MENU_'+language.upper()+'.md'))
    shutil.copy2(ROOT/'ci/install_fresh.py',release/'install-fresh.py')
    shutil.copy2(ROOT/'install-new-host.py',release/'install-new-host.py')
    for name in ('LICENSE', 'THIRD_PARTY_NOTICES.md'):
        shutil.copy2(ROOT / name, release / name)
    (release / 'README.txt').write_text(
        'M300 Classic only. MCU application starts at 0x08008000. No bootloader image.\n'
        f"M300 Classic {META['distribution_version']} host and MCU {META['mcu_release']}.\n"
        'Fresh KIAUH installation: FIRST_INSTALL_EN.md or FIRST_INSTALL_PL.md.\n'
        'Existing M300 Klipper installation: INSTALL_EN.md or INSTALL_PL.md.\n'
        'HOST_SOURCE contains the M300 Klippy source overlay.\n'
        'CI performs software checks and a real ARM build, not physical printer tests.\n')
    if args.fluidd:
        frontend = args.fluidd / 'M300_FLUIDD.zip'
        expected = (args.fluidd / 'SHA256SUMS').read_text().split()
        if expected != [digest(frontend), frontend.name]:
            raise ValueError('Fluidd build checksum mismatch')
        with zipfile.ZipFile(frontend) as archive:
            if 'fluidd-m300/index.html' not in archive.namelist() or archive.testzip() is not None:
                raise ValueError('Invalid compiled Fluidd artifact')
        shutil.copy2(frontend, release / frontend.name)
        shutil.copy2(ROOT / 'ci/install_orange_pi.py', release / 'install-orange-pi.py')
    hashes = {str(p.relative_to(release)): digest(p) for p in sorted(release.rglob('*'))
              if p.is_file() and p.name not in ('SHA256SUMS', OWNER)}
    (release / 'SHA256SUMS').write_text(''.join(value + '  ' + name + '\n' for name, value in hashes.items()))
    print(json.dumps({'status': 'PASS_M300_RELEASE_PACKAGE', 'files': len(hashes),
                      'm3b_payload_bytes': container['payload_bytes'], 'flashed': False}))


if __name__ == '__main__':
    main()
