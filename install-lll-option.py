#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Opt-in R1 trial installer for native M300 hosts. No MCU flashing."""
import argparse
import base64
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import pwd
from urllib.error import URLError

ROOT=Path(__file__).resolve().parent
sys.path.insert(0,str(ROOT/'host/update_template'))
import m300_optional_config as layout
from m300_lll_runtime_patch import PATCHES, patch_runtime

MODULES=(*PATCHES,'m300_lll_policy.py','m300_lll_local.py','m300_lll_bridge.py')
UNIT=Path('/etc/systemd/system/m300-lll.service')
MARKER='# Managed by M300 LLL trial installer\n'


def run(*args,check=True,capture=False):
    return subprocess.run([str(a) for a in args],check=check,text=True,
                          stdout=subprocess.PIPE if capture else None,
                          stderr=subprocess.PIPE if capture else None)


def blob(data):
    return hashlib.sha1(b'blob '+str(len(data)).encode()+b'\0'+data).hexdigest()


def read(path):
    if path.is_symlink():raise ValueError('Refusing symlink '+str(path))
    return path.read_bytes()


def old(path):
    if path.is_symlink():raise ValueError('Refusing symlink '+str(path))
    return read(path) if path.exists() else None


def atomic(path,data):
    if path.is_symlink():raise ValueError('Refusing symlink '+str(path))
    if data is None:
        path.unlink(missing_ok=True);return
    path.parent.mkdir(parents=True,exist_ok=True)
    mode=path.stat().st_mode & 0o777 if path.exists() else 0o600
    fd,tmp=tempfile.mkstemp(prefix='.'+path.name+'.',dir=path.parent)
    try:
        with os.fdopen(fd,'wb') as f:
            f.write(data);f.flush();os.fsync(f.fileno())
        os.chmod(tmp,mode);os.replace(tmp,path)
    finally:
        if os.path.exists(tmp):os.unlink(tmp)


def check_graph(config):
    # This trial supports the ordinary M300 direct include layout. Do not
    # accidentally activate an optional cfg through an existing wildcard.
    seen=set()
    def visit(path):
        if path in seen:raise ValueError('Repeated configuration include: '+str(path))
        seen.add(path)
        _,sections,_=layout.sections(read(path))
        for name,block in sections:
            if not name.startswith('include '):continue
            original=layout.HEADER.match(block)[1].decode().strip()[8:].strip()
            if not re.fullmatch(r'[A-Za-z0-9_.-]+\.cfg',original):
                raise ValueError('Trial requires explicit local cfg includes: '+original)
            if original.lower() in layout.OPTION_FILES and path!=config:
                raise ValueError('Optional includes belong in printer.cfg')
            visit(config.parent/original)
    visit(config)


def config_plan(config,mode):
    check_graph(config)
    desired,report=layout.plan(config,read,mode)
    for name in layout.OPTION_FILES:
        path=config.parent/name
        existing=old(path)
        desired[path]=existing if existing is not None else read(ROOT/'host/config'/name)
    return desired,report


def serial_path(explicit):
    candidates=sorted(Path('/dev/serial/by-id').glob('usb-Klipper_stm32f072*'))
    if explicit:
        selected=Path(explicit)
        if selected not in candidates:raise ValueError('Select the LLL STM32F072 by-id path')
    else:
        if len(candidates)!=1:raise ValueError('Use --serial with the LLL STM32F072 by-id path')
        selected=candidates[0]
    if not selected.exists():raise ValueError('LLL USB device is absent')
    return selected


def sidecar_config(data,serial,mode):
    s=data.decode()
    s,n=re.subn(r'(?m)^serial:[^\r\n]*$',lambda _: 'serial: '+str(serial),s)
    if n!=1:raise ValueError('Unrecognized sidecar serial setting')
    s,n=re.subn(r'(?m)^#?\s*\[include drive\.cfg\][ \t]*$',
                '[include drive.cfg]' if mode in ('buffer','both') else '# [include drive.cfg]',s)
    if n!=1:raise ValueError('Unrecognized sidecar drive include')
    return s.encode()


def unit_text(user,home,root,python):
    side=home/'lll-plus/sidecar';sock=home/'lll-plus/run'
    for v in (user,home,root,python,side,sock):
        if not re.fullmatch(r'[A-Za-z0-9_./-]+',str(v)):
            raise ValueError('Unsupported systemd path/account '+str(v))
    return (MARKER+'[Unit]\nDescription=Optional M300 LLL PLUS Klipper\nAfter=local-fs.target\n'
            '[Service]\nType=simple\nUser='+user+'\nWorkingDirectory='+str(side)+'\n'
            'UMask=0077\nExecStart='+str(python)+' '+str(root/'klippy/klippy.py')+' '+str(side/'printer.cfg')+
            ' -I '+str(sock/'console')+' -a '+str(sock/'klippy.sock')+' -l '+str(sock/'klippy.log')+
            '\nKillSignal=SIGINT\nTimeoutStopSec=10\nRestart=on-failure\nRestartSec=2\n'
            '[Install]\nWantedBy=multi-user.target\n').encode()


def wait_sidecar(path,timeout=20.):
    limit=time.monotonic()+timeout
    error='No response'
    while time.monotonic()<limit:
        try:
            with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as s:
                s.settimeout(.75);s.connect(str(path))
                s.sendall(b'{"id":1,"method":"objects/query","params":{"objects":{"m300_lll_local":null}}}\x03')
                buf=bytearray()
                while b'\x03' not in buf:
                    b=s.recv(8192)
                    if not b:raise OSError('Sidecar closed socket')
                    buf.extend(b)
                    if len(buf)>262144:raise ValueError('Oversized sidecar response')
                v=json.loads(bytes(buf).split(b'\x03',1)[0])['result']['status']['m300_lll_local']
                if v.get('ready') and v.get('mask') is not None and not v.get('busy'):
                    return v
                error=str(v.get('fault') or 'not Ready')
        except (OSError,ValueError,TypeError,KeyError) as e:error=str(e)
        time.sleep(.5)
    raise ValueError('Sidecar did not reach idle Ready: '+error)


def set_unit(data):
    if data is None:
        run('sudo','rm','-f',UNIT)
    else:
        with tempfile.NamedTemporaryFile() as f:
            f.write(data);f.flush()
            run('sudo','install','-m','0644',f.name,UNIT)
    run('sudo','systemctl','daemon-reload')


def startup_diagnostics(deploy, info):
    """Capture the exact current-session error before rollback replaces it."""
    result={}
    try:
        current=deploy.printer('/printer/info')
        result['state']=current.get('state')
        result['state_message']=current.get('state_message')
    except (OSError,ValueError,KeyError) as exc:
        result['state_query_error']=str(exc)
    try:
        with Path(info['log_file']).open('rb') as f:
            f.seek(0,2);f.seek(max(0,f.tell()-512*1024))
            lines=f.read().decode(errors='replace').rsplit('Start printer at ',1)[-1].splitlines()
        keys=('shutdown','M300_HOST_START','M300_LATCHED_GUARD','guard fault','Traceback', 'Error configuring','MCU error','mcu_identify')
        result['startup_log']=[l for l in lines if any(k.lower() in l.lower() for k in keys)][-35:]
    except (OSError,KeyError) as exc:result['log_error']=str(exc)
    return result


def wait_main(deploy, info, *, allow_operator_restart=False):
    """Wait for a new main process; no automatic reset of a latched MCU.

    If the known native get_config refusal occurs, an operator may explicitly
    issue FIRMWARE_RESTART after reading the guard reason. The sidecar stays
    unarmed. No motion is authorized by this installer.
    """
    deadline=time.monotonic()+45.
    reason='No response'
    offered=False
    while time.monotonic()<deadline:
        try:
            current=deploy.printer('/printer/info')
            state=current.get('state');reason=current.get('state_message') or state
            if state=='ready':return
            if state in ('error','shutdown') and not offered:
                diag=startup_diagnostics(deploy,info)
                print(json.dumps(dict(status='M300_STARTUP_DIAGNOSTICS',**diag),indent=2),flush=True)
                if (allow_operator_restart and sys.stdin.isatty()
                        and "Can not update MCU 'mcu' config as it is shutdown" in str(reason)):
                    offered=True
                    print('Main MCU is latched. No automatic reset was sent. Review the current guard reason above.\n'
                          'Only if this is a known previous-host/heartbeat shutdown and hardware is safe, '
                          'issue FIRMWARE_RESTART in Fluidd, then press Enter here.\n'
                          'For any unexplained hardware fault or to abort, type ABORT and press Enter.',flush=True)
                    answer=input('Operator restart performed [Enter / ABORT]: ').strip().upper()
                    if answer:raise ValueError('Operator aborted; '+str(reason))
                    deadline=time.monotonic()+45.
                else:
                    raise ValueError('Main Klipper startup refused: '+str(reason))
            elif offered and state in ('error','shutdown'):
                # Give the explicit operator restart time to transition, but
                # never send a second reset or silently accept shutdown.
                pass
        except (URLError,TimeoutError) as exc:reason=str(exc)
        time.sleep(1.)
    raise ValueError('Main Klipper did not reach Ready: '+str(reason))


def active(name):return run('systemctl','is-active','--quiet',name,check=False).returncode==0


def enabled(name):return run('systemctl','is-enabled','--quiet',name,check=False).returncode==0


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--mode',choices=('none','buffer','mdm','both'),default='none')
    p.add_argument('--serial')
    p.add_argument('--offline-config',type=Path,help='Read-only plan on copied printer.cfg')
    p.add_argument('--apply',action='store_true')
    a=p.parse_args(argv)
    if a.offline_config:
        if a.apply:p.error('Offline plan is read-only')
        desired,report=config_plan(a.offline_config.resolve(),a.mode)
        print(json.dumps(dict(status='PLAN_OFFLINE',mode=a.mode,**report,
                              files=[str(k) for k,v in desired.items() if old(k)!=v]),indent=2));return
    if os.geteuid()==0:p.error('Run as the Klipper service account, not root')
    home=Path.home().resolve();user=pwd.getpwuid(os.getuid()).pw_name
    spec=importlib.util.spec_from_file_location('m300_deploy',ROOT/'ci/install_orange_pi.py')
    deploy=importlib.util.module_from_spec(spec);spec.loader.exec_module(deploy)
    info=deploy.require_idle()
    if info.get('state')!='ready':raise ValueError('Trial requires Ready, not a recovery state')
    root=Path(info['klipper_path']).resolve();config=Path(info['config_file']).resolve()
    if not root.is_relative_to(home) or not config.is_relative_to(home):raise ValueError('Unexpected host/config path')
    python=home/'klippy-env/bin/python'
    if not python.is_file():raise ValueError('Klipper Python environment is missing')
    desired,report=config_plan(config,a.mode)
    runtime_hooks=[]
    for name in MODULES:
        target=root/'klippy/extras'/name;installed=old(target)
        if name in PATCHES:
            source,hook_report=patch_runtime(name,installed)
            runtime_hooks.append(hook_report)
        else:
            source=read(ROOT/'host/klippy/extras'/name);compile(source,name,'exec')
            if installed is not None and installed!=source:
                raise ValueError('Unknown installed optional runtime '+name+'; refusing to overwrite')
        desired[target]=source
    before_unit=old(UNIT)
    if before_unit is not None and not before_unit.startswith(MARKER.encode()):raise ValueError('Unowned m300-lll.service')
    side=home/'lll-plus/sidecar';sock=home/'lll-plus/run'
    new_unit=before_unit
    port=None
    if a.mode!='none':
        port=serial_path(a.serial)
        main_serial=deploy.printer('/printer/objects/query?configfile')['status']['configfile']['settings']['mcu']['serial']
        if Path(main_serial).resolve()==port.resolve():raise ValueError('LLL must not be the main MCU')
        target=side/'printer.cfg';existing=old(target)
        desired[target]=sidecar_config(existing if existing is not None else read(ROOT/'host/lll-sidecar/printer.cfg'),port,a.mode)
        target=side/'drive.cfg';existing=old(target)
        desired[target]=existing if existing is not None else read(ROOT/'host/lll-sidecar/drive.cfg')
        new_unit=unit_text(user,home,root,python)
    originals={k:old(k) for k in desired}
    changes={k:v for k,v in desired.items() if originals[k]!=v}
    print(json.dumps(dict(status='PLAN_LLL_TRIAL',mode=a.mode,serial=str(port) if port else None,
                          **report,runtime_hooks=runtime_hooks,files=[str(k) for k in changes],mcu_flashed=False),indent=2),flush=True)
    if not a.apply:return
    if port is not None and not shutil.which('fuser'):raise ValueError('Install psmisc (fuser) before applying')
    old_active=active('m300-lll.service');old_enabled=enabled('m300-lll.service')
    if old_active:
        if not before_unit:raise ValueError('Unexpected active sidecar')
        wait_sidecar(sock/'klippy.sock',timeout=2.)
    elif port is not None and run('fuser','-s',port,check=False).returncode==0:
        raise ValueError('LLL USB is busy; stop earlier diagnostic processes')
    run('sudo','-v');deploy.require_idle()
    backup=Path(tempfile.mkdtemp(prefix='lll-install-',dir=home/'lll-plus' if (home/'lll-plus').is_dir() else home))
    receipt=backup/'before.json'
    receipt.write_text(json.dumps(dict(files=[dict(path=str(k),before=None if originals[k] is None else base64.b64encode(originals[k]).decode(),after_sha256=hashlib.sha256(v).hexdigest()) for k,v in changes.items()],unit=None if before_unit is None else base64.b64encode(before_unit).decode(),unit_active=old_active,unit_enabled=old_enabled),indent=2));receipt.chmod(0o600)
    written=[];main_stopped=False;unit_changed=False
    # The optional-only modules and sidecar configuration are not used by
    # the current main process until its configuration is restarted. Stage
    # and verify them while the main MCU still receives its heartbeat.
    optional_paths={root/'klippy/extras'/n for n in MODULES if n not in PATCHES}
    optional_paths.update((side/'printer.cfg',side/'drive.cfg'))
    def write_group(auxiliary):
        for k,v in changes.items():
            if (k in optional_paths)!=auxiliary:continue
            if old(k)!=originals[k]:raise ValueError('File changed since plan: '+str(k))
            atomic(k,v);written.append(k)
    try:
        if old_active:run('sudo','systemctl','stop','m300-lll.service')
        if port is not None and run('fuser','-s',port,check=False).returncode==0:raise ValueError('LLL USB still busy')
        deploy.require_idle()
        write_group(True)
        if a.mode!='none':
            sock.mkdir(parents=True,exist_ok=True,mode=0o700)
            if sock.is_symlink() or sock.stat().st_uid!=os.getuid():raise ValueError('Unsafe sidecar socket directory')
            sock.chmod(0o700)
            if new_unit!=before_unit:unit_changed=True;set_unit(new_unit)
            run('sudo','systemctl','enable','--now','m300-lll.service')
            state=wait_sidecar(sock/'klippy.sock')
            if bool(state.get('drive_present'))!=(a.mode in ('buffer','both')):raise ValueError('Unexpected sidecar drive mode')
            if state.get('auto') or state.get('armed') or state.get('busy'):
                raise ValueError('Sidecar must be disarmed before main update')
            print('LLL_SIDECAR_READY_MAIN_STILL_RUNNING',flush=True)
        elif before_unit is not None:run('sudo','systemctl','disable','--now','m300-lll.service')
        # Only now stop the main service. No sidecar startup or USB wait is
        # allowed inside this main-MCU heartbeat interruption.
        deploy.require_idle()
        run('sudo','systemctl','stop','klipper.service');main_stopped=True
        write_group(False)
        run('sudo','systemctl','start','klipper.service')
        wait_main(deploy,info,allow_operator_restart=True)
        groups=deploy.restore_macro_groups(ROOT/'host/update_template',config.parent)
    except BaseException:
        if main_stopped:
            print(json.dumps(dict(status='MAIN_STARTUP_BEFORE_ROLLBACK',**startup_diagnostics(deploy,info)),indent=2),flush=True)
        print('LLL trial failed; rollback: '+str(receipt),file=sys.stderr)
        if main_stopped:
            run('sudo','systemctl','stop','klipper.service',check=False)
        if before_unit is not None or unit_changed:
            run('sudo','systemctl','disable','--now','m300-lll.service',check=False)
        for k in reversed(written):atomic(k,originals[k])
        if unit_changed:set_unit(before_unit)
        if before_unit is not None:
            if old_enabled:run('sudo','systemctl','enable','m300-lll.service')
            if old_active:run('sudo','systemctl','start','m300-lll.service')
        if main_stopped:
            run('sudo','systemctl','start','klipper.service')
            try:
                wait_main(deploy,info,allow_operator_restart=False)
                print('ROLLBACK_MAIN_READY',flush=True)
            except Exception as exc:
                print('ROLLBACK_FILES_RESTORED_MAIN_NOT_READY: '+str(exc),file=sys.stderr,flush=True)
        raise
    print(json.dumps(dict(status='INSTALLED_LLL_TRIAL',mode=a.mode,backup=str(receipt),macro_groups=groups,
                          mcu_flashed=False,automatic_motion_armed=False),indent=2))

if __name__=='__main__':
    try:main()
    except (OSError,ValueError,KeyError,TypeError,subprocess.CalledProcessError) as e:
        sys.exit('LLL installer stopped: '+str(e))
