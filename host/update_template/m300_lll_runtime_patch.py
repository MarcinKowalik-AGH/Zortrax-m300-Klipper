# SPDX-License-Identifier: GPL-3.0-or-later
"""Version-preserving LLL hooks for the installed M300 runtime.

Never replace a whole core M300 module with a different release. Match the
six exact integration contexts, preserve unrelated code, and compile both
the input and result before the trial installer changes anything.
"""
import hashlib

PATCHES = {
    "m300_menu.py": [
        [
            "                (self.t('Load the material'), ('native_gcode','M300_LOAD'))]\n        raise self._error('unknown OEM section')\n\n    def rows(self, now):",
            "                (self.t('Load the material'), ('native_gcode','M300_LOAD'))] + self._lll_rows()\n        raise self._error('unknown OEM section')\n\n    def _lll_rows(self):\n        rows = []\n        if self.printer.lookup_object('m300_lll_bridge buffer', None) is not None:\n            rows.append(('Filament buffer', ('page', 'lll_buffer')))\n        if self.printer.lookup_object('m300_lll_bridge mdm', None) is not None:\n            rows.append(('Filament sensor', ('page', 'lll_mdm')))\n        return rows\n\n    def rows(self, now):"
        ],
        [
            "        if native and self.page in OEM_PAGES:\n            title, rows = self.oem_rows(self.page)\n            return title, self._notice(rows)\n        if native and self.page == 'fan_test':",
            "        if native and self.page in OEM_PAGES:\n            title, rows = self.oem_rows(self.page)\n            return title, self._notice(rows)\n        if native and self.page in ('lll_buffer', 'lll_mdm'):\n            kind = 'buffer' if self.page == 'lll_buffer' else 'mdm'\n            obj = self.printer.lookup_object('m300_lll_bridge ' + kind, None)\n            if obj is None:\n                return 'Filament options', back + [('Not installed', None)]\n            v = obj.get_status(now)\n            prefix = 'M300_BUFFER_' if kind == 'buffer' else 'M300_MDM_'\n            rows = back + [('Link: ' + ('OK' if v.get('online') else 'Offline'), None),\n                           ('Enabled: ' + ('Yes' if v.get('enabled') else 'No'), None),\n                           ('Disable / Stop', ('native_gcode', prefix+'DISABLE')),\n                           ('Enable', ('native_gcode', prefix+'ENABLE')),\n                           ('Reset fault', ('native_gcode', prefix+'RESET'))]\n            if kind == 'buffer':\n                rows += [('Load filament', ('native_gcode', 'M300_LOAD')),\n                         ('Unload filament', ('native_gcode', 'M300_UNLOAD')),\n                         ('Feed 10mm', ('native_gcode', 'M300_BUFFER_FEED LENGTH=10')),\n                         ('Retract 10mm', ('native_gcode', 'M300_BUFFER_RETRACT LENGTH=10')),\n                         ('Auto qualified: ' + str(bool(v.get('auto_qualified'))), None)]\n            else:\n                rows += [('Present: ' + str(v.get('mdm_present')), None),\n                         ('Edges: ' + str(v.get('edges', 0)), None),\n                         ('Motion monitor: ' + str(bool(v.get('motion_qualified'))), None)]\n            if v.get('option_fault') or v.get('fault') or v.get('command_error'):\n                rows.append((self.clean(v.get('option_fault') or v.get('fault') or v.get('command_error'), 80), None))\n            return ('Filament buffer' if kind == 'buffer' else 'Filament sensor'), self._notice(rows)\n        if native and self.page == 'fan_test':"
        ],
        [
            "                return 'Klipper', self._notice(rows)\n            motion =",
            "                return 'Klipper', self._notice(rows + self._lll_rows())\n            motion ="
        ]
    ],
    "m300_filament.py": [
        [
            "        self._check_owner()\n        self._sensor(transport and self.machine.state in ('LOADING', 'PURGING'))\n        measured, actual_target = temperatures['hotend']",
            "        self._check_owner()\n        self._sensor(transport and self.machine.state in ('LOADING', 'PURGING'))\n        lll = self.printer.lookup_object('m300_lll_bridge', None)\n        if transport and lll is not None:\n            lll.guard_material(self.machine.state)\n        measured, actual_target = temperatures['hotend']"
        ]
    ],
    "m300_print_control.py": [
        [
            "    def cmd_RESUME(self,gcmd):\n        if self.context is None:",
            "    def cmd_RESUME(self,gcmd):\n        lll = self.printer.lookup_object('m300_lll_bridge', None)\n        if lll is not None:lll.guard_print()\n        if self.context is None:"
        ],
        [
            "    def cmd_start(self,gcmd):\n        target=self._temperature_target(gcmd,'EXTRUDER_TEMP',self.hotend,",
            "    def cmd_start(self,gcmd):\n        lll = self.printer.lookup_object('m300_lll_bridge', None)\n        if lll is not None:lll.guard_print()\n        target=self._temperature_target(gcmd,'EXTRUDER_TEMP',self.hotend,"
        ]
    ]
}

KNOWN_RELEASES = {
    "m300_menu.py": {
        "e46a75c2d13f33d6975cb13ab006df9b7c3070fe": [
            "v1.0.2",
            "v1.0.3"
        ],
        "a0f0fc6cf6a7edd1899df0ed71787026ad262b26": [
            "v1.0.4",
            "orange-pi"
        ]
    },
    "m300_filament.py": {
        "bf52a44bf7bd547caf111b751220b5a87797b0ce": [
            "v1.0.2",
            "v1.0.3",
            "v1.0.4",
            "orange-pi"
        ]
    },
    "m300_print_control.py": {
        "cfc1613528655b16df6001f91e8137c95492fe12": [
            "v1.0.2"
        ],
        "bd65adf505649c0abe1e6fe64881db20aaf39a49": [
            "v1.0.3",
            "v1.0.4",
            "orange-pi"
        ]
    }
}


def blob_sha(data):
    return hashlib.sha1(b'blob '+str(len(data)).encode()+b'\0'+data).hexdigest()


def apply_contexts(text, pairs, name):
    changed = 0
    for index, (before, after) in enumerate(pairs, 1):
        if text.count(after) == 1 and before not in text.replace(after, '', 1):
            continue
        if text.count(after) != 0 or text.count(before) != 1:
            raise ValueError(f'{name}: LLL integration context {index} is missing or ambiguous; '
                             'installed file was not modified')
        text = text.replace(before, after, 1)
        changed += 1
    return text, changed


def patch_runtime(name, installed):
    if name not in PATCHES:
        raise ValueError('Not an LLL integration target: '+name)
    if installed is None:
        raise ValueError('Missing installed M300 module: '+name)
    git_blob = blob_sha(installed)
    digest = hashlib.sha256(installed).hexdigest()
    try:
        crlf = b'\r\n' in installed
        if crlf and (b'\n' in installed.replace(b'\r\n', b'') or
                     b'\r' in installed.replace(b'\r\n', b'')):
            raise ValueError('mixed line endings')
        text = installed.decode('utf-8')
        if crlf:
            text = text.replace('\r\n', '\n')
        compile(text, name, 'exec')
        result, changed = apply_contexts(text, PATCHES[name], name)
        compile(result, name, 'exec')
        check, more = apply_contexts(result, PATCHES[name], name)
        if check != result or more:
            raise ValueError('non-idempotent LLL hook plan')
        if crlf:
            result = result.replace('\n', '\r\n')
        data = result.encode('utf-8')
    except (ValueError, SyntaxError, UnicodeError) as exc:
        raise ValueError(f'{exc}; installed SHA256={digest}; Git blob={git_blob}') from exc
    return data, dict(module=name, git_blob=git_blob, sha256=digest,
                      reference_releases=KNOWN_RELEASES[name].get(git_blob, []),
                      hooks_added=changed, hooks_total=len(PATCHES[name]),
                      verification='EXACT_CONTEXTS_AND_PYTHON_COMPILE')
