# SPDX-License-Identifier: GPL-3.0-or-later
"""Conservative activation of the existing M300 startup lifecycle."""
import re
from pathlib import Path
from m300_optional_config import sections, split_saved, meaningful

LIFECYCLE_BLOB = 'b2ef1d105d877283d3a940ca82fbe8969f9509d8'
LATCH_MESSAGE = "Can not update MCU 'mcu' config as it is shutdown"


def lifecycle_plan(config, read):
    root = Path(config)
    files = {}
    def visit(path):
        if path in files:
            raise ValueError('Repeated cfg include: '+str(path))
        data = read(path)
        files[path] = data
        for name, block in sections(data)[1]:
            if not name.startswith('include '):
                continue
            match = re.match(rb'\[include\s+([^\]\r\n]+)\]', block, re.I)
            if not match:
                raise ValueError('Invalid cfg include')
            child = match[1].decode().strip()
            if not re.fullmatch(r'[A-Za-z0-9_.-]+\.cfg', child):
                raise ValueError('Lifecycle repair requires explicit local cfg includes: '+child)
            visit(root.parent/child)
    visit(root)
    entries = [(p,n,b) for p,data in files.items() for n,b in sections(data)[1]]
    mcu = [b for _,n,b in entries if n=='mcu']
    if len(mcu)!=1 or not any(re.fullmatch(rb'restart_method\s*[:=]\s*command(?:\s*#.*)?',l,re.I)
                              for l in meaningful(mcu[0])):
        raise ValueError('Lifecycle requires a single main MCU with restart_method: command')
    life = [(p,b) for p,n,b in entries if n=='m300_lifecycle']
    if len(life)>1:
        raise ValueError('Duplicate m300_lifecycle sections')
    if life:
        p,b = life[0]
        for line in meaningful(b):
            if re.match(rb'reconnect_on_host_start\s*[:=]',line,re.I):
                if not re.fullmatch(rb'reconnect_on_host_start\s*[:=]\s*(?:true|yes|on|1)(?:\s*#.*)?',line,re.I):
                    raise ValueError('Existing lifecycle reconnect is explicitly disabled or invalid')
        return p,files[p],False
    target = root.parent/'m300_services.cfg'
    if target not in files:
        raise ValueError('Expected active m300_services.cfg')
    body,saved = split_saved(files[target])
    nl = b'\r\n' if b'\r\n' in body else b'\n'
    addition = nl.join((b'# Existing M300 native startup recovery (heartbeat only).',
                        b'[m300_lifecycle]',b'reconnect_on_host_start: True',b''))
    updated = body.rstrip(b'\r\n')+nl+nl+addition+nl+saved
    return target,updated,True


def check_constants(constants):
    try:
        compatible = (constants.get('M300_MODEL')=='M300_CLASSIC'
                      and int(constants.get('M300_ABI',0))==1
                      and int(constants.get('M300_OLED_HOSTLINK_ABI',0))==1)
    except (TypeError,ValueError,AttributeError):
        compatible=False
    if not compatible:
        raise ValueError('Main MCU did not report the required M300 ABI and OLED host-link ABI')
