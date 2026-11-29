#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Bounded LLL PLUS centering acceptance test. No install or auto arming."""
import argparse
import json
import time
import urllib.request

BASE = 'http://127.0.0.1:7125'
QUERY = ('/printer/objects/query?m300_lll_bridge&webhooks=state'
         '&print_stats=state&pause_resume=is_paused&idle_timeout=state'
         '&extruder=target&heater_bed=target')


def rpc(path, payload=None):
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(BASE + path, data=data,
                                 headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=3) as response:
        result = json.load(response)
    if 'error' in result:
        raise RuntimeError(str(result['error']))
    return result['result']


def send(command):
    rpc('/printer/gcode/script', {'script': command})


def hall(s):
    pins = s['pins']
    high = [p for p in ('PB4', 'PB3', 'PB2') if pins[p] is True]
    if any(type(pins[p]) is not bool for p in ('PB4', 'PB3', 'PB2')) or len(high) > 1:
        raise RuntimeError('Ambiguous Hall snapshot: ' + str(pins))
    return high[0] if high else 'GAP'


def read_state():
    v = rpc(QUERY)['status']
    s = v['m300_lll_bridge']
    if (v['webhooks']['state'] != 'ready' or
            v['print_stats']['state'] not in ('standby', 'complete', 'cancelled', 'error') or
            v['pause_resume']['is_paused'] or
            v['idle_timeout']['state'] not in ('Idle', 'Ready') or
            v['extruder']['target'] != 0 or v['heater_bed']['target'] != 0):
        raise RuntimeError('M300 must be Ready, idle and heaters off')
    if (s['mode'] != 'IDLE' or not s['online'] or not s['ready'] or
            not s['lease_active'] or not s['drive_present'] or s['auto'] or s['armed'] or
            s['buffer_enabled'] or s['mdm_enabled'] or s['fault'] or s['buffer_fault'] or
            s['mdm_fault'] or s['command_error'] or
            s['buffer_present'] is not True or s['mdm_present'] is not True):
        raise RuntimeError('Unsafe diagnostic state: ' + json.dumps(s, sort_keys=True))
    hall(s)
    return s


def idle(s):
    return not s['busy'] and not s['pending'] and s['remaining_mm'] == 0


def side_params(side):
    return ('PB4', 'PB2', 'M300_BUFFER_FEED') if side == 'feed' else ('PB2', 'PB4', 'M300_BUFFER_RETRACT')


def check(s, epoch, opposite):
    if s['link_epoch'] != epoch:
        raise RuntimeError('Link epoch changed; no retry')
    h = hall(s)
    if h == opposite:
        raise RuntimeError('Opposite Hall reached; stop and verify physical direction')
    return h


def run_trial(side, limit, query=read_state, command=send, sleep=time.sleep, clock=time.monotonic):
    start, opposite, macro = side_params(side)
    s = query()
    if not idle(s) or hall(s) != start:
        raise RuntimeError('Start requires idle ' + start + '=HIGH; actual ' + hall(s))
    epoch, initial_edges = s['link_epoch'], s['edges']
    issued = 0
    attempted = False
    try:
        for _ in range(limit):
            s = query()
            h = check(s, epoch, opposite)
            if not idle(s):
                raise RuntimeError('Unexpected pending or busy motion')
            if h == 'PB3':
                return {'result': 'CENTER_REACHED', 'side': side, 'commanded_mm': issued,
                        'edges_delta': s['edges'] - initial_edges}
            if not issued and h != start:
                raise RuntimeError('Initial Hall changed before the first pulse')
            attempted = True
            command(macro + ' LENGTH=1')
            issued += 1
            seen_busy = center_seen = False
            deadline = clock() + 6.
            while clock() < deadline:
                s = query()
                h = check(s, epoch, opposite)
                center_seen |= h == 'PB3'
                seen_busy |= s['busy'] or s['remaining_mm'] != 0
                if seen_busy and idle(s):
                    break
                sleep(.1)
            else:
                raise RuntimeError('Pulse completion not confirmed; no further movement')
            sleep(.4)
            s = query()
            h = check(s, epoch, opposite)
            if not idle(s):
                raise RuntimeError('Motion not settled')
            print('PULSE', issued, 'HALL', h, 'EDGES_DELTA', s['edges'] - initial_edges, flush=True)
            if h == 'PB3' or center_seen:
                sleep(.4)
                s = query()
                h = check(s, epoch, opposite)
                if not idle(s):
                    raise RuntimeError('Motion not settled after center')
                return {'result': 'CENTER_REACHED' if h == 'PB3' else 'CENTER_TRANSIENT',
                        'side': side, 'commanded_mm': issued, 'edges_delta': s['edges'] - initial_edges}
        return {'result': 'TRAVEL_LIMIT_NO_CENTER', 'side': side, 'commanded_mm': issued,
                'edges_delta': s['edges'] - initial_edges}
    except BaseException:
        if attempted:
            try:
                command('M300_BUFFER_STOP')
                print('STOP_REQUESTED', flush=True)
            except Exception as exc:
                print('STOP_NOT_CONFIRMED:', exc, flush=True)
        raise


def self_test():
    def snap(h, busy=False, edges=0):
        return dict(pins={p: p == h for p in ('PB4', 'PB3', 'PB2')}, busy=busy,
                    pending=False, remaining_mm=0, edges=edges, link_epoch=0)

    def scenario(side, states, expected, limit=2):
        it, cmds = iter(states), []
        result = run_trial(side, limit, query=lambda: next(it), command=cmds.append,
                           sleep=lambda _: None, clock=lambda: 0.)
        assert result['result'] == expected, result
        assert all(c.endswith('LENGTH=1') for c in cmds), cmds
        assert len(cmds) <= limit
        return cmds

    for side, initial in [('feed', 'PB4'), ('retract', 'PB2')]:
        cmds = scenario(side, [snap(initial), snap(initial), snap('GAP', True), snap('PB3'),
                               snap('PB3'), snap('PB3')], 'CENTER_REACHED')
        assert len(cmds) == 1 and cmds[0].startswith(side_params(side)[2])
    scenario('feed', [snap('PB4'), snap('PB4'), snap('GAP', True), snap('GAP'),
                      snap('GAP')], 'TRAVEL_LIMIT_NO_CENTER', limit=1)
    scenario('feed', [snap('PB4'), snap('PB4'), snap('PB3', True), snap('GAP'),
                      snap('GAP'), snap('GAP')], 'CENTER_TRANSIENT')
    states = iter([snap('PB4'), snap('PB4'), snap('PB2', True)])
    cmds = []
    try:
        run_trial('feed', 2, query=lambda: next(states), command=cmds.append,
                  sleep=lambda _: None, clock=lambda: 0.)
    except RuntimeError as exc:
        assert 'Opposite Hall' in str(exc) and cmds[-1] == 'M300_BUFFER_STOP'
    else:
        raise AssertionError('Opposite Hall not rejected')
    print('SELF_TEST_PASS: feed, retract, travel limit, transient center, opposite Hall')


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--side', choices=('feed', 'retract'))
    p.add_argument('--limit', type=int, default=10, choices=range(1, 11))
    p.add_argument('--self-test', action='store_true')
    a = p.parse_args()
    if a.self_test:
        self_test()
        return
    if not a.side:
        p.error('--side is required')
    print(json.dumps(run_trial(a.side, a.limit), sort_keys=True))


if __name__ == '__main__':
    try:
        main()
    except (RuntimeError, OSError, ValueError, KeyError) as exc:
        raise SystemExit('LLL_TRIAL_STOPPED: ' + str(exc))
