# SPDX-License-Identifier: GPL-3.0-or-later
"""Conservative M300 option layout migration. No hardware or service access."""
import re
from pathlib import Path

DUPLICATES = frozenset(('m300_settings', 'm300_models', 'm300_print_ui',
                        'm300_print_control', 'm300_browser', 'm300_sd'))
OPTION_FILES = ('m300_lll_common.cfg', 'm300_lll_buffer.cfg', 'm300_mdm.cfg')
HEADER = re.compile(rb'(?m)^\[([^\]\r\n]+)\][ \t]*(?:\r?\n|$)')
SAVE = re.compile(rb'(?m)^#\*#.*SAVE_CONFIG.*(?:\r?\n|$)')


def split_saved(data):
    m = SAVE.search(data)
    return (data[:m.start()], data[m.start():]) if m else (data, b'')


def sections(data):
    body, saved = split_saved(data)
    ms = list(HEADER.finditer(body))
    if not ms:
        return body, [], saved
    return body[:ms[0].start()], [(m[1].decode().strip().lower(),
           body[m.start():ms[i+1].start() if i+1<len(ms) else len(body)])
           for i,m in enumerate(ms)], saved


def meaningful(block):
    return tuple(line.strip() for line in block.splitlines()[1:]
                 if line.strip() and not line.lstrip().startswith((b'#',b';')))


def clean_operations(services, operations):
    _, ss, _ = sections(services)
    prefix, ops, saved = sections(operations)
    kept, removed = [], []
    for name, block in ops:
        if name not in DUPLICATES:
            kept.append(block)
            continue
        matches = [b for n,b in ss if n==name]
        if not matches:
            # Older/custom configurations may still own the section here.
            kept.append(block)
            continue
        if len(matches)!=1 or (meaningful(block) and meaningful(block)!=meaningful(matches[0])):
            raise ValueError('Conflicting service section '+name+'; reconcile explicitly')
        removed.append(name)
    return prefix+b''.join(kept)+saved, removed


def organize_root(data, mode='preserve'):
    if mode not in ('preserve','none','buffer','mdm','both'):
        raise ValueError('Unknown LLL option mode')
    body,saved=split_saved(data)
    nl=b'\r\n' if b'\r\n' in body else b'\n'
    # Direct includes only. Refuse ambiguous wildcard/alternate paths for
    # optional files; an installer must inspect the active include graph too.
    pattern=re.compile(rb'(?mi)^[ \t]*(?P<comment>#[ \t]*)?\[include[ \t]+(?P<file>m300_(?:lll_common|lll_buffer|mdm)\.cfg)\][ \t]*(?:\r?\n|$)')
    matches=list(pattern.finditer(body))
    counts={n:0 for n in OPTION_FILES}
    active=set()
    for m in matches:
        name=m['file'].decode().lower()
        counts[name]+=1
        if m['comment'] is None:active.add(name)
    if any(v>1 for v in counts.values()):
        raise ValueError('Duplicate LLL include; reconcile explicitly')
    if mode=='preserve':
        if bool(active & set(OPTION_FILES[1:])) != (OPTION_FILES[0] in active):
            raise ValueError('LLL common include does not match enabled options')
    else:
        active=set()
        if mode!='none':active.add(OPTION_FILES[0])
        if mode in ('buffer','both'):active.add(OPTION_FILES[1])
        if mode in ('mdm','both'):active.add(OPTION_FILES[2])
    # Remove the old three-line block and known headings only, preserving
    # unrelated comments and every byte of the SAVE_CONFIG suffix.
    body=pattern.sub(b'',body)
    body=re.sub(rb'(?m)^# (?:Optional LLL PLUS and MDM[^\r\n]*|Shared LLL transport; buffer and MDM are independent)\r?\n',b'',body)
    header=b'# Optional LLL PLUS and MDM (independent, explicit runtime enable)'
    lines=[header]+[(b'' if n in active else b'# ')+b'[include '+n.encode()+b']' for n in OPTION_FILES]
    body=body.rstrip(b'\r\n')+nl+nl+nl.join(lines)+nl+nl
    return body+saved, sorted(active)


def plan(config, read, mode='preserve'):
    """Paths and byte reads supplied by caller; no writes."""
    config=Path(config)
    root=read(config)
    _, rs, _=sections(root)
    names=[n for n,_ in rs]
    for name in ('m300_services.cfg','m300_operations.cfg'):
        if names.count('include '+name)!=1:
            raise ValueError('Expected exactly one direct include '+name)
    ops=config.parent/'m300_operations.cfg'
    services=config.parent/'m300_services.cfg'
    cleaned,removed=clean_operations(read(services),read(ops))
    updated,active=organize_root(root,mode)
    return {config:updated,ops:cleaned}, {'removed_duplicate_sections':sorted(removed),
                                         'active_optional_includes':active}
