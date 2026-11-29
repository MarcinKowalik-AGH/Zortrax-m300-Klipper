#!/usr/bin/env python3
# Marcin Kowalik <mkowalik@agh.edu.pl>
# install_orange_pi.py - Aktualizuje działającego Klippera na Orange Pi albo na żądanie wdraża gotowe zasoby Fluidd.
"""Update M300 Classic Klipper, with a separate opt-in Fluidd web update."""
import argparse
from contextlib import closing, contextmanager
import fcntl
import hashlib
from http.client import HTTPConnection, HTTPException
from ipaddress import ip_address
import json
import math
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import time
from urllib.error import URLError
from urllib.request import urlopen
from zipfile import ZipFile

PACKAGE = Path(__file__).resolve().parent
MOONRAKER = 'http://127.0.0.1:7125'
DEFAULT_FLUIDD_PORT = 4480
INSTALL_STATE_NAME = '.m300-installer.json'
LEGACY_WEB_MARKER = '.m300-fluidd-build'
HTML_CONTENT_TYPES = ('text/html',)
JS_CONTENT_TYPES = ('application/javascript', 'text/javascript', 'application/x-javascript')
WEB_ASSET = re.compile(
    rb'''\b(src|href)\s*=\s*["'](?:\./|/)?(assets/[\w.-]+-[\w-]+\.(js|css))["']''', re.I)
LOOPBACK_HOSTS = ('127.0.0.1', '::1')
MIN_REPAIR_ASSETS = 3
WEB_RELOAD_TIMEOUT = 5
OLD_PAD_GEOMETRY_ERROR = 'pad widths and edge_margin must leave a positive inset (width <= 100 mm)'
BUGGY_MAINTENANCE_SHA256 = '16ca09b60c14c2503b5a77bce1c7f7b939938161b9953e55a4d06a9268da3a88'
BUSY_OBJECTS = ('m300_job', 'm300_motion', 'm300_filament',
                'm300_calibration', 'm300_maintenance', 'm300_pad_mesh', 'm300_nvm',
                'm300_sd', 'm300_thermal', 'm300_fans')
IDLE_QUERY = '/printer/objects/query?' + '&'.join((
    'print_stats=state', 'pause_resume=is_paused', 'idle_timeout=state', 'm300_print_control=busy,paused',
    'toolhead=print_time,estimated_print_time', 'extruder=target', 'heater_bed=target',
    *(name + '=busy' for name in BUSY_OBJECTS)))


def run(*args, capture=False, cwd=None):
    result = subprocess.run(args, check=True, text=True, stdout=subprocess.PIPE if capture else None,
                            cwd=cwd)
    return result.stdout


def printer(endpoint):
    with urlopen(MOONRAKER + endpoint, timeout=5) as response:
        return json.load(response)['result']


def startup_status_failure(info):
    """Recognize only the exact R29 early-Moonraker software regression."""
    if info.get('state') != 'shutdown' or 'Unhandled exception during run' not in info.get('state_message',''):
        return False
    try:
        target=Path(info['klipper_path'])/'klippy/extras/m300_native_maintenance.py'
        if hashlib.sha256(target.read_bytes()).hexdigest()!=BUGGY_MAINTENANCE_SHA256:
            return False
        with Path(info['log_file']).open('rb') as stream:
            stream.seek(0,2);stream.seek(max(0,stream.tell()-512*1024))
            text=stream.read().decode(errors='replace')
        # Never authorize recovery from a traceback in an older session.
        session=text.rsplit('Start printer at ',1)[-1]
        return ('/extras/m300_native_maintenance.py' in session
                and "AttributeError: 'M300NativeMaintenance' object has no attribute 'hotend'" in session)
    except (OSError,KeyError,TypeError):
        return False


def pending_counter_startup_failure(info):
    # A previous host timed out before it could identify the board or
    # inspect the guard. A native shutdown after Ready is a different case.
    message = info.get('state_message', '')
    missing = "Unable to obtain 'm300_factory_counter_result' response"
    if info.get('state') not in ('error', 'shutdown') or not (
            "Previous MCU 'mcu' shutdown: M300 local guard latched" in message
            or 'M300 factory counter recovery: ' + missing in message):
        return False
    status = printer('/printer/objects/query?m300_mcu=ready,identified,connected,'
                     'native_initialization,hardware&'
                     'm300_lifecycle=startup_reconnect')['status']
    board = status.get('m300_mcu') or {}
    hardware = board.get('hardware') or {}
    link = (status.get('m300_lifecycle') or {}).get('startup_reconnect') or {}
    return (board.get('ready') is False and board.get('identified') is False
            and board.get('connected') is False
            and board.get('native_initialization') == 'NOT_STARTED'
            and hardware.get('factory_counter_pending') is True
            and hardware.get('factory_counter_sync') == 'RECOVERY_REQUIRED'
            and hardware.get('factory_counter_error') == missing
            and link.get('decision') == 'NOT_CHECKED')


def require_idle(*,repair_startup=False, recover_counter_startup=False):
    info = printer('/printer/info')
    if info['state'] != 'ready':
        if recover_counter_startup and pending_counter_startup_failure(info):
            return info
        if repair_startup:
            if startup_status_failure(info):return info
            raise ValueError('Startup repair requires the exact early-status R29 exception in the current session')
        # The preceding adapter rejected edge_margin=0 while reading config,
        # before MCU connection. Allow installing its fix from this one known
        # startup error; print_stats does not exist yet in that state. This
        # never accepts a runtime shutdown, active print or unknown error.
        if info['state'] == 'error' and OLD_PAD_GEOMETRY_ERROR in info.get('state_message',''):
            return info
        raise ValueError('Wait until Klipper is Ready and the printer is idle')
    status = printer(IDLE_QUERY)['status']
    message = 'Wait until Klipper is Ready and the printer is idle'
    if status['print_stats']['state'] not in ('standby', 'complete', 'cancelled', 'error'):
        raise ValueError(message)
    control = status.get('m300_print_control') or {}
    if (status['pause_resume']['is_paused'] is not False or control.get('paused')
            or status['idle_timeout']['state'] not in ('Idle', 'Ready')):
        raise ValueError(message + ' (paused or moving)')
    for name in ('m300_print_control', *BUSY_OBJECTS):
        if (status.get(name) or {}).get('busy'):
            raise ValueError(message + f' ({name} is busy)')
    toolhead = status['toolhead']
    clocks = (toolhead['print_time'], toolhead['estimated_print_time'])
    if not all(isinstance(value, (int, float)) and math.isfinite(value) for value in clocks):
        raise ValueError(message + ' (motion clocks are unavailable)')
    if clocks[0] > clocks[1]:
        raise ValueError(message + ' (motion is still queued)')
    if status['extruder']['target'] != 0 or status['heater_bed']['target'] != 0:
        raise ValueError(message + ' (turn off both heater targets)')
    return info


def nginx_sites(config):
    lexer = shlex.shlex(config, posix=True, punctuation_chars='{};')
    lexer.whitespace_split = True
    stack, words, sites = [], [], []
    for item in lexer:
        for token in item if set(item) <= set('{};') else (item,):
            if token == '{':
                site = stack[-1][1] if stack else None
                if words == ['server']:
                    site = {'ports': set(), 'roots': set(), 'listen': set()}
                    sites.append(site)
                stack.append((words, site))
            elif token == '}':
                stack.pop()
            elif token == ';':
                if stack and words:
                    block, site = stack[-1]
                    if site is not None and block == ['server'] and words[0] == 'listen':
                        site['ports'].add(words[1].rsplit(':', 1)[-1])
                        site['listen'].add(words[1])
                    serves_index = (block == ['server'] or
                                    block in (['location', '/'], ['location', '=', '/'],
                                              ['location', '=', '/index.html'],
                                              ['location', '^~', '/']))
                    if site is not None and serves_index and words[0] in ('root', 'alias'):
                        site['roots'].add(words[1])
            else:
                words.append(token)
                continue
            words = []
    return sites


def nginx_root(config, port):
    sites = nginx_sites(config)
    matching = [site for site in sites if str(port) in site['ports']]
    roots = set().union(*(site['roots'] for site in matching))
    if len(roots) != 1 or any(not site['roots'] for site in matching):
        raise ValueError(f'Could not identify one Fluidd web root on nginx port {port}; use --fluidd-root')
    root = roots.pop()
    if '$' in root or not Path(root).is_absolute():
        raise ValueError('Fluidd web root must be an absolute directory; use --fluidd-root')
    return Path(root)


def nginx_probe_hosts(config, port, root):
    """Probe the selected site's numeric listen addresses, including LAN-only sites."""
    hosts = []
    for site in nginx_sites(config):
        if not any(Path(path).resolve() == root for path in site['roots']):
            continue
        for endpoint in sorted(site['listen']):
            address, separator, number = endpoint.rpartition(':')
            if endpoint == str(port) or (number == str(port) and address in ('*', '0.0.0.0')):
                hosts.append('127.0.0.1')
            elif separator and number == str(port):
                try:
                    ip = ip_address(address.strip('[]'))
                except ValueError:
                    continue
                hosts.append('::1' if ip.is_unspecified else str(ip))
    return tuple(dict.fromkeys(hosts)) or LOOPBACK_HOSTS


def verified_web_root(path, *, repair_source=None):
    root = path.resolve(strict=True)
    if len(root.parts) >= 3 and not (root / '.git').exists():
        index = root / 'index.html'
        if '<title>fluidd</title>' in index.read_text(encoding='utf-8').lower():
            return root
        if recoverable_web_files(root, repair_source):
            return root
    raise ValueError(f'Expected a dedicated Fluidd web directory at {root}')



def valid_port(value):
    """An explicit/saved port is never silently changed to another endpoint."""
    if isinstance(value, bool):
        raise ValueError('Fluidd port must be an integer from 1 to 65535')
    try:
        port = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError('Fluidd port must be an integer from 1 to 65535') from exc
    if str(port) != str(value) or not 1 <= port <= 65535:
        raise ValueError('Fluidd port must be an integer from 1 to 65535')
    return port


def load_install_state(config_dir):
    """Read a local receipt, outside the checksum-protected Git package."""
    path = Path(config_dir) / INSTALL_STATE_NAME
    if not path.exists():
        return None
    try:
        if path.is_symlink() or path.stat().st_size > 4096:
            raise ValueError('Invalid installer state file')
        state = json.loads(path.read_text())
        if (state.get('schema') != 1 or not isinstance(state.get('fluidd_root'), str)
                or not Path(state['fluidd_root']).is_absolute()):
            raise ValueError('Invalid installer state fields')
        state['fluidd_port'] = valid_port(state['fluidd_port'])
        return state
    except (ValueError, KeyError, AttributeError, OSError) as exc:
        raise ValueError('Invalid saved Fluidd selection; use --port or --fluidd-root '
                         'to select the real endpoint again') from exc


def select_fluidd(config, port=None, root=None, saved=None, *, repair_source=None):
    """Explicit arguments > revalidated receipt > 4480 > one unique Fluidd.

    Never edit nginx, migrate ports, trust an unverified remembered directory,
    or guess when two installations are present. Legacy 4080/80 installations
    are accepted only if identification is unambiguous or explicitly requested.
    """
    def verify(path):
        return verified_web_root(path, repair_source=repair_source)

    if port is not None:
        port = valid_port(port)
        candidate = verify(root or nginx_root(config, port))
        return candidate, port, 'explicit'
    if root is not None:
        candidate = verify(root)
        matches = []
        for site in nginx_sites(config):
            for value in site['ports']:
                try:
                    number = valid_port(value)
                    if verify(nginx_root(config, number)) == candidate:
                        matches.append(number)
                except (ValueError, OSError):
                    continue
        matches = set(matches)
        if DEFAULT_FLUIDD_PORT in matches:
            return candidate, DEFAULT_FLUIDD_PORT, 'explicit-root'
        if len(matches) == 1:
            return candidate, matches.pop(), 'explicit-root'
        raise ValueError('Supply --port with --fluidd-root when nginx does not '
                         'identify exactly one listen port for this directory')
    if saved is not None:
        number = valid_port(saved['fluidd_port'])
        try:
            candidate = verify(nginx_root(config, number))
            if str(candidate) != saved['fluidd_root']:
                raise ValueError('Saved web root changed')
        except (ValueError, OSError) as exc:
            raise ValueError('Saved Fluidd endpoint no longer matches nginx; '
                             'use --port or --fluidd-root to select it explicitly') from exc
        return candidate, number, 'saved-revalidated'
    sites = nginx_sites(config)
    if any(str(DEFAULT_FLUIDD_PORT) in site['ports'] for site in sites):
        # Ambiguity at the preferred port is an error, not a reason to silently
        # update an unrelated second server on a different port.
        return (verify(nginx_root(config, DEFAULT_FLUIDD_PORT)),
                DEFAULT_FLUIDD_PORT, 'default-4480')
    candidates = set()
    for value in set().union(*(site['ports'] for site in sites)):
        try:
            number = valid_port(value)
            candidate = verify(nginx_root(config, number))
            candidates.add((candidate, number))
        except (ValueError, OSError):
            continue
    if len(candidates) != 1:
        raise ValueError('Could not identify exactly one Fluidd installation '
                         '(preferred port 4480); use --port or --fluidd-root')
    candidate, number = candidates.pop()
    return candidate, number, 'unique-nginx-detection'


def save_install_state(config_dir, root, port):
    """Commit a receipt only AFTER successful host and web deployment."""
    target = Path(config_dir) / INSTALL_STATE_NAME
    state = dict(schema=1, fluidd_port=valid_port(port),
                 fluidd_root=str(verified_web_root(root)))
    fd, name = tempfile.mkstemp(prefix='.m300-installer-', dir=target.parent)
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(state, stream, indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, target)
    finally:
        Path(name).unlink(missing_ok=True)
    return target

def extract_web(archive, destination):
    with ZipFile(archive) as bundle:
        for name in bundle.namelist():
            if Path(name).is_absolute() or '..' in Path(name).parts:
                raise ValueError('Unsafe Fluidd archive member')
        bundle.extractall(destination)
    source = verified_web_root(destination / 'fluidd-m300')
    for path in source.rglob('*'):
        path.chmod(0o755 if path.is_dir() else 0o644)
    return source


def same_web_contents(source, root, *, http_verified):
    ignored = {Path(LEGACY_WEB_MARKER)}
    if (root / 'config.json').is_file():
        ignored.add(Path('config.json'))

    def paths(directory):
        return {path.relative_to(directory): path for path in directory.rglob('*')
                if path.relative_to(directory) not in ignored}

    try:
        new, old = paths(source), paths(root)
        if new.keys() != old.keys():
            return False
        for name, incoming in new.items():
            existing = old[name]
            required = 0o005 if incoming.is_dir() else 0o004
            if (existing.is_symlink() or incoming.is_dir() != existing.is_dir()
                    or (not http_verified and existing.stat().st_mode & required != required)):
                return False
            if incoming.is_file() and (not existing.is_file()
                                       or incoming.read_bytes() != existing.read_bytes()):
                return False
    except OSError:
        return False
    return True


def web_probe_files(root):
    index = (root / 'index.html').read_bytes()
    assets = WEB_ASSET.findall(index)
    if not any(attr.lower() == b'src' and suffix.lower() == b'js' for attr, _, suffix in assets):
        return ()
    files = {'/': (index, HTML_CONTENT_TYPES)}
    for _, name, suffix in assets:
        path = name.decode('ascii')
        if '/' + path not in files:
            types = JS_CONTENT_TYPES if suffix.lower() == b'js' else ('text/css',)
            files['/' + path] = (static_asset(root, path), types)
    return tuple((path, body, types) for path, (body, types) in files.items())


def static_asset(root, name):
    path = root / name
    try:
        if path.resolve() == path and path.is_file():
            return path.read_bytes()
    except (OSError, RuntimeError):
        pass
    return None


def recoverable_web_files(root, source):
    index = root / 'index.html'
    if (source is None or index.is_symlink() or not index.is_file()
            or index.stat().st_size != 0):
        return ()
    manifest = static_asset(source, 'manifest.webmanifest')
    if not manifest or static_asset(root, 'manifest.webmanifest') != manifest:
        return ()
    assets = []
    matching = 0
    for path, expected, types in web_probe_files(source)[1:]:
        existing = static_asset(root, path.lstrip('/'))
        assets.append((path, existing, types))
        matching += bool(expected) and existing == expected
    if matching < MIN_REPAIR_ASSETS:
        return ()
    return (('/', b'', HTML_CONTENT_TYPES), *assets)


def matching_web_files(host, port, files):
    matching = set()
    with closing(HTTPConnection(host, port, timeout=2)) as connection:
        for path, expected, content_types in files:
            if expected is None:
                continue
            try:
                connection.request('GET', f'{path}?m300_probe={time.monotonic_ns()}',
                                   headers={'Cache-Control': 'no-cache', 'Connection': 'close'})
                with connection.getresponse() as response:
                    if (response.status == 200 and response.headers.get_content_type() in content_types
                            and response.read(len(expected) + 1) == expected):
                        matching.add(path)
            except (OSError, HTTPException):
                break
    return matching


def local_web_host(root, port, *, repair_source=None, hosts=LOOPBACK_HOSTS):
    if port is None:
        return None, False
    try:
        files = web_probe_files(root) or recoverable_web_files(root, repair_source)
    except OSError:
        return None, False
    degraded = None
    for host in hosts:
        observed = matching_web_files(host, port, files)
        nonempty = {path for path, body, _ in files if body and path in observed}
        if files and len(nonempty) == len(files):
            return host, True
        # A matching index or two matching named assets tie the observed
        # endpoint to this Fluidd site even when other requests fail.
        if '/' in nonempty or len(nonempty) >= 2:
            degraded = degraded or host
    return degraded, False


# Linux renameat2(RENAME_EXCHANGE) keeps the nginx path populated at every
# instant. Run this fixed helper under the system Python for protected roots.
EXCHANGE_DIRS = """
import ctypes
import os
import sys

parent = os.open(os.path.dirname(sys.argv[1]), os.O_RDONLY | os.O_DIRECTORY)
try:
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    left, right = (os.fsencode(os.path.basename(path)) for path in sys.argv[1:])
    if rename(parent, left, parent, right, 2) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    os.fsync(parent)
finally:
    os.close(parent)
"""


def exchange_web(root, backup, execute):
    if root.parent != backup.parent:
        raise ValueError('Fluidd backup and site must be in the same directory')
    execute('sudo', '/usr/bin/python3', '-I', '-c', EXCHANGE_DIRS, root, backup)


@contextmanager
def web_lock(root):
    descriptor = os.open(root.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError('Another Fluidd update is in progress') from exc
        yield
    finally:
        os.close(descriptor)


def deploy_web(source, root, *, port=None, execute=run, hosts=LOOPBACK_HOSTS):
    with web_lock(root):
        return _deploy_web(source, root, port, execute, hosts)


def _deploy_web(source, root, port, execute, hosts):
    local_host, healthy = local_web_host(root, port, repair_source=source, hosts=hosts)
    expected = web_probe_files(source) if port is not None else ()
    if port is not None and (not expected or any(not body for _, body, _ in expected)):
        raise ValueError('Missing or empty Fluidd startup asset in the package')
    identical = same_web_contents(source, root, http_verified=healthy)
    if identical and (healthy or port is None):
        return None
    if identical and local_host is None:
        raise ValueError(f'FLUIDD_HTTP_UNVERIFIED: files match but nginx did not serve '
                         f'the Fluidd index and startup assets on {hosts} port {port}')

    # The candidate becomes the retained previous site in the very same
    # syscall that activates it. Interrupted cleanup can only leave a backup.
    stage = Path(execute('sudo', 'mktemp', '-d', '--tmpdir=' + str(root.parent),
                         '--suffix=.previous', '.m300-fluidd.XXXXXX', capture=True).strip())
    candidate = stage.stat()
    original = root.stat()
    try:
        execute('sudo', 'cp', '-a', '--', str(source) + '/.', stage)
        config = root / 'config.json'
        if config.is_file():
            execute('sudo', 'cp', '-pL', '--', config, stage / config.name)
        execute('sudo', 'chmod', '--reference=' + str(root), stage)
        execute('sudo', 'chown', '--reference=' + str(root), stage)
        execute('sudo', 'sync', '-f', stage)
        reloaded = False
        try:
            exchange_web(root, stage, execute)
            execute('sudo', 'systemctl', 'reload', 'nginx')
            reloaded = True
            if port is not None:
                deadline = time.monotonic() + WEB_RELOAD_TIMEOUT
                while True:
                    if any(len(matching_web_files(host, port, expected)) == len(expected)
                           for host in hosts):
                        break
                    if time.monotonic() >= deadline:
                        raise ValueError(f'FLUIDD_HTTP_UNVERIFIED: nginx did not serve '
                                         f'the deployed page and startup assets on {hosts} port {port}')
                    time.sleep(.2)
        except BaseException:
            if os.path.samestat(original, stage.stat()):
                exchange_web(root, stage, execute)
                if reloaded:
                    execute('sudo', 'systemctl', 'reload', 'nginx')
            raise
    finally:
        if os.path.samestat(candidate, stage.stat()):
            execute('sudo', 'rm', '-rf', '--', stage)
    return stage


def restore_web(root, backup, *, execute=run):
    if backup is None:
        return
    with web_lock(root):
        exchange_web(root, backup, execute)
        execute('sudo', 'systemctl', 'reload', 'nginx')
        execute('sudo', 'rm', '-rf', '--', backup)


def restore_host(host, args, receipt, *, restart_moonraker=False):
    if receipt is None:
        return
    run('sudo', 'systemctl', 'stop', 'klipper.service')
    try:
        run(sys.executable, 'install.py', *args, '--rollback', receipt, cwd=host)
    finally:
        run('sudo', 'systemctl', 'start', 'klipper.service')
        if restart_moonraker:
            run('sudo', 'systemctl', 'restart', 'moonraker.service')


def apply_host(host, args, plan, *, repair_startup=False, recover_counter_startup=False):
    if plan['status'] == 'ALREADY_M300_HOST':
        if repair_startup:
            raise ValueError('Startup repair found no host files to replace')
        wait_ready()
        return
    if plan['status'] != 'PLAN_M300_HOST':
        raise ValueError('Unexpected host install plan')
    require_idle(repair_startup=repair_startup, recover_counter_startup=recover_counter_startup)
    restart_moonraker = any(Path(p).name == 'moonraker.conf' for p in plan.get('files', ()))
    run('sudo', 'systemctl', 'stop', 'klipper.service')
    try:
        applied = json.loads(run(sys.executable, 'install.py', *args, '--apply', cwd=host, capture=True))
        receipt = applied.get('receipt')
        if applied['status'] != 'ALREADY_M300_HOST' and not receipt:
            raise ValueError('Host installer returned no backup receipt')
    except BaseException:
        run('sudo', 'systemctl', 'start', 'klipper.service')
        raise
    try:
        run('sudo', 'systemctl', 'start', 'klipper.service')
        if restart_moonraker:
            run('sudo', 'systemctl', 'restart', 'moonraker.service')
        # The exact legacy startup repair may still require the operator to
        # clear a latched MCU fault, so only normal updates wait for Ready.
        if not repair_startup:
            wait_ready()
    except BaseException as exc:
        try:
            restore_host(host, args, receipt, restart_moonraker=restart_moonraker)
        except (ValueError, OSError, subprocess.CalledProcessError) as restore_error:
            raise ValueError(f'{exc}; host rollback failed using {receipt}: {restore_error}') from exc
        raise
    return receipt


def wait_ready():
    deadline = time.monotonic() + 45
    reason = ''
    while time.monotonic() < deadline:
        try:
            info = printer('/printer/info')
            if info['state'] == 'ready':
                return
            reason = info.get('state_message') or info['state']
        except (URLError, TimeoutError) as exc:
            reason = str(exc)
        time.sleep(1)
    raise ValueError(f'Klipper did not reach Ready after the host update: {reason}')


def rollback_web_source(backup, root):
    if (not backup.is_absolute() or backup.is_symlink()
            or not re.fullmatch(r'\.m300-fluidd\.[A-Za-z0-9]{6}\.previous', backup.name)
            or backup.parent.resolve(strict=True) != root.parent
            or backup.resolve(strict=True) == root):
        raise ValueError('Select the absolute fluidd_backup directory beside this Fluidd site')
    return verified_web_root(backup)


def restore_macro_groups(host, config_directory):
    # A UI database error must not roll back a verified host or web update.
    try:
        return json.loads(run(sys.executable, str(host/'setup_fluidd.py'), '--apply',
                              '--config-directory', str(config_directory), capture=True))
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        return dict(status='FLUIDD_GROUPS_REPAIR_REQUIRED', reason=str(exc))


def update_fluidd(args):
    run('sudo', '-v')
    config = run('sudo', 'nginx', '-T', capture=True)
    saved = None
    if args.port is None and args.fluidd_root is None:
        try:
            config_file = printer('/printer/info')['config_file']
        except (OSError, ValueError, KeyError):
            pass
        else:
            saved = load_install_state(Path(config_file).parent)
    with tempfile.TemporaryDirectory(prefix='m300-fluidd-') as temp:
        source = extract_web(PACKAGE / 'M300_FLUIDD.zip', Path(temp))
        root, port, selection = select_fluidd(
            config, args.port, args.fluidd_root, saved, repair_source=source)
        print(json.dumps(dict(status='FLUIDD_ENDPOINT_SELECTED', fluidd_port=port,
                              fluidd_root=str(root), source=selection)))
        restoring = args.restore_fluidd is not None
        if restoring:
            source = rollback_web_source(args.restore_fluidd, root)
        backup = deploy_web(source, root, port=port, hosts=nginx_probe_hosts(config, port, root))
    status = 'RESTORED_M300_FLUIDD' if restoring else 'INSTALLED_M300_FLUIDD'
    try:
        groups = restore_macro_groups(PACKAGE/'M300_HOST', Path(printer('/printer/info')['config_file']).parent)
    except (OSError, ValueError, KeyError) as exc:
        groups = dict(status='FLUIDD_GROUPS_REPAIR_REQUIRED', reason=str(exc))
    print(json.dumps(dict(status=status, macro_groups=groups, fluidd_root=str(root),
                          fluidd_port=port, selection=selection, fluidd_http_verified=True,
                          fluidd_backup=str(backup) if backup else None, mcu_flashed=False)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    web = parser.add_mutually_exclusive_group()
    web.add_argument('--restore-fluidd', type=Path, metavar='BACKUP',
                     help='Restore static Fluidd files from a previous installer backup')
    web.add_argument('--update-fluidd', action='store_true',
                        help='Update the Fluidd web files only; leave Klipper and Moonraker alone')
    parser.add_argument('--port', type=valid_port, default=None,
                        help='With --update-fluidd, select the existing Fluidd port (default 4480)')
    parser.add_argument('--fluidd-root', type=Path, help='Override web root detection with --update-fluidd')
    parser.add_argument('--organize-config', action='store_true',
                        help='Organize current configuration, retaining hardware values and saved PID')
    parser.add_argument('--qualified-first-print-z', action='store_true',
                        help='Explicitly apply the mechanically qualified 2026-11-11 M300 Z profile')
    recovery = parser.add_mutually_exclusive_group()
    recovery.add_argument('--recover-counter-startup', action='store_true',
                          help='Update a host blocked before guard identification by a pending counter reply; require Ready')
    recovery.add_argument('--repair-startup',action='store_true',
                        help='Repair the verified R29 early-status crash while Shutdown; no MCU reset')
    args = parser.parse_args()
    web_only = args.update_fluidd or args.restore_fluidd is not None
    if web_only and (args.organize_config or args.qualified_first_print_z or args.repair_startup
                     or args.recover_counter_startup):
        parser.error('Fluidd web operations are separate from Klipper host options')
    if not (PACKAGE / 'SHA256SUMS').is_file():
        parser.exit(1, 'Run this installer from the extracted GitHub Actions artifact.\n')
    if os.geteuid() == 0:
        parser.exit(1, 'Run as the Klipper account on the Orange Pi.\n')
    try:
        run('sha256sum', '-c', '--quiet', 'SHA256SUMS', cwd=PACKAGE)
        if web_only:
            update_fluidd(args)
            return
        info = require_idle(repair_startup=args.repair_startup, recover_counter_startup=args.recover_counter_startup)
        host = PACKAGE / 'M300_HOST'
        host_args = ('--root', info['klipper_path'], '--config', info['config_file'])
        if args.organize_config:
            host_args += ('--organize-config',)
        if args.qualified_first_print_z:
            host_args += ('--qualified-first-print-z',)
        plan = json.loads(run(sys.executable, 'install.py', *host_args, cwd=host, capture=True))
        run('sudo', '-v')
        host_receipt = apply_host(host, host_args, plan, repair_startup=args.repair_startup,
                                  recover_counter_startup=args.recover_counter_startup)
        if args.repair_startup:
            print(json.dumps(dict(status='REPAIRED_M300_SERVICE_STARTUP',
                next_command='FIRMWARE_RESTART',mcu_flashed=False,mcu_reset=False,
                host_update=plan['host_update'],host_receipt=host_receipt)))
            return
        groups = restore_macro_groups(host, Path(info['config_file']).parent)
        print(json.dumps(dict(status='INSTALLED_M300_HOST', host_update=plan['host_update'],
                              host_receipt=host_receipt, macro_groups=groups, mcu_flashed=False)))
    except (ValueError, OSError, KeyError, IndexError, TypeError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f'M300 installation stopped: {exc}\n')


if __name__ == '__main__':
    main()
