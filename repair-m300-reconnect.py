#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Restore the existing native M300 startup recovery before optional LLL setup."""
import argparse
import base64
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

ROOT=Path(__file__).resolve().parent
sys.path.insert(0,str(ROOT/'host/update_template'))
from m300_reconnect_config import lifecycle_plan, check_constants, LIFECYCLE_BLOB, LATCH_MESSAGE


def read(path):
    if path.is_symlink():raise ValueError('Refusing symlink '+str(path))
    return path.read_bytes()


def blob(data):
    return hashlib.sha1(b'blob '+str(len(data)).encode()+b'\0'+data).hexdigest()


def atomic(path,data):
    fd,tmp=tempfile.mkstemp(prefix='.'+path.name+'.',dir=path.parent)
    try:
        with os.fdopen(fd,'wb') as f:
            f.write(data);f.flush();os.fsync(f.fileno())
        os.chmod(tmp,path.stat().st_mode & 0o777)
        os.replace(tmp,path)
    finally:
        if os.path.exists(tmp):os.unlink(tmp)


def main_pid():
    return int(subprocess.check_output(['systemctl','show','-p','MainPID','--value','klipper.service'],text=True).strip() or 0)


def status(deploy):
    data=deploy.printer('/printer/info')
    try:
        life=deploy.printer('/printer/objects/query?m300_lifecycle')['status'].get('m300_lifecycle',{})
    except (OSError,ValueError,KeyError):
        life={}
    return data,life.get('startup_reconnect',{})


def wait_current(deploy,timeout=60.):
    """Never accept cached Ready from the process that was just stopped."""
    deadline=time.monotonic()+timeout
    last={}
    while time.monotonic()<deadline:
        try:
            info,life=status(deploy)
            pid=main_pid()
            if pid>0 and info.get('process_id')==pid:
                last=dict(state=info.get('state'),message=info.get('state_message'),startup_reconnect=life)
                if info.get('state')=='ready':return last
                if life.get('decision')=='HARDWARE_OR_EXPLICIT_SHUTDOWN_REQUIRES_OPERATOR':break
        except (OSError,ValueError,KeyError,subprocess.CalledProcessError) as exc:
            last={'query_error':str(exc)}
        time.sleep(1.)
    print(json.dumps(dict(status='RECONNECT_NOT_READY',**last),indent=2),flush=True)
    raise ValueError('Main not Ready; existing guard was not bypassed. Inspect startup_reconnect and klippy.log')


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--apply',action='store_true')
    p.add_argument('--offline-config',type=Path)
    a=p.parse_args(argv)
    if a.offline_config:
        if a.apply:p.error('Offline plan is read-only')
        path,data,changed=lifecycle_plan(a.offline_config.resolve(),read)
        print(json.dumps(dict(status='PLAN_RECONNECT_OFFLINE',file=str(path),changed=changed),indent=2));return
    if os.geteuid()==0:p.error('Run as Klipper service account')
    spec=importlib.util.spec_from_file_location('m300_deploy',ROOT/'ci/install_orange_pi.py')
    deploy=importlib.util.module_from_spec(spec);spec.loader.exec_module(deploy)
    info=deploy.printer('/printer/info')
    def preflight(current):
        if current.get('state')=='ready':deploy.require_idle()
        elif current.get('state')=='error' and LATCH_MESSAGE in current.get('state_message',''):
            pass  # Only this exact native get_config refusal; no direct reset.
        else:raise ValueError('Not idle Ready or recognized MCU configuration refusal')
        if current.get('process_id')!=main_pid() or not main_pid():raise ValueError('Main Klipper process not identified')
        constants=deploy.printer('/printer/objects/query?mcu=mcu_constants')['status']['mcu']['mcu_constants']
        check_constants(constants)
    preflight(info)
    home=Path.home().resolve();root=Path(info['klipper_path']).resolve();config=Path(info['config_file']).resolve()
    if not root.is_relative_to(home) or not config.is_relative_to(home):raise ValueError('Unexpected host/config path')
    module=read(root/'klippy/extras/m300_lifecycle.py')
    if blob(module)!=LIFECYCLE_BLOB:raise ValueError('Installed lifecycle does not match the official v1.0.2-v1.0.4 module')
    compile(module,'m300_lifecycle.py','exec')
    target,data,changed=lifecycle_plan(config,read)
    old=read(target)
    print(json.dumps(dict(status='PLAN_M300_RECONNECT',file=str(target),changed=changed,
                          installed_lifecycle_blob=blob(module),mcu_flashed=False,
                          automatic_recovery='official lifecycle: prior host session/heartbeat only'),indent=2),flush=True)
    if not a.apply:return
    if not changed:
        if info['state']=='ready':print('RECONNECT_READY_ALREADY_CONFIGURED');return
        _,life=status(deploy)
        print(json.dumps(dict(status='RECONNECT_ALREADY_CONFIGURED',startup_reconnect=life),indent=2),flush=True)
        raise ValueError('Lifecycle already enabled; do not repeat an unresolved MCU reset')
    subprocess.run(['sudo','-v'],check=True)
    preflight(deploy.printer('/printer/info'))
    if read(target)!=old:raise ValueError('Configuration changed since plan')
    backup=Path(tempfile.mkdtemp(prefix='m300-reconnect-',dir=config.parent))/'before.json'
    backup.write_text(json.dumps(dict(path=str(target),before=base64.b64encode(old).decode(),after_sha256=hashlib.sha256(data).hexdigest()),indent=2))
    backup.chmod(0o600)
    atomic(target,data)
    print('M300_RECONNECT_CONFIG_SAVED '+str(backup),flush=True)
    subprocess.run(['sudo','systemctl','restart','klipper.service'],check=True)
    # Keep the canonical lifecycle configuration and its diagnostic evidence
    # if hardware refuses startup. Do not run automatic reset loops.
    result=wait_current(deploy)
    print(json.dumps(dict(status='RECONNECT_READY',backup=str(backup),**result),indent=2))

if __name__=='__main__':
    try:main()
    except (OSError,ValueError,KeyError,TypeError,subprocess.CalledProcessError) as exc:
        sys.exit('M300 reconnect repair stopped: '+str(exc))
