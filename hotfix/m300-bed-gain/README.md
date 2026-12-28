# M300 Classic — hotfix: slow bed heat-up, 600 s

**Configuration-only field candidate, 28 December 2026.** This does not flash MCU firmware, replace the host or Fluidd, edit PID, calibration, mesh, temperature sensor definitions, max power, temperature limits or other protection settings. The bed stays limited to a 105°C setpoint and 120°C host cutoff in the observed profile. Existing custom extruder settings are preserved. The already-published R16.17 `verify_heater extruder` 40 s section is restored if absent.

The sample log shows a native bed heating-rate shutdown at 90.4°C (100°C target, requested PWM 100%). Bed warm-up continued but slowed. It also shows an earlier hotend reheat shutdown and a separate earlier ADC raw-range fault. This patch is a user-selected 600-second gain window, not a diagnosis of the electrical or sensor system. **A continuously stalled bed can now go about ten minutes before the native initial-heating check shuts it down.** Never use this setting to conceal a heater, thermistor, wiring, MOSFET, or power supply fault. Inspect those if the measured temperature does not rise normally, and do the first heating test attended; disable heaters immediately for anomalous readings, no rise, smell, smoke or excessive heating.

## Install on Orange Pi

Run as the `klipper` account. Stop any print, turn off both heaters and let the printer cool. The installer uses the local Moonraker HTTP API to require idle or shutdown state and zero heater targets before writing; if it cannot verify that status it aborts. It does not restart the printer.

```sh
python3 install.py           # dry run, shows exact diff
python3 install.py --apply   # create backups, write and verify
```

Then use `FIRMWARE_RESTART` in Fluidd when safe. Confirm the effective section is `[verify_heater heater_bed]` with `check_gain_time: 600`. The native `heating_gain`, `hysteresis` and `max_error` remain unchanged (defaults 2°C, 5°C and 120 where not overridden). The script handles included config files, refuses ambiguous sections and preserves SAVE_CONFIG data. It does not replace existing custom extruder verification settings. Test the bed alone under supervision in steps before trying concurrent heaters; confirm targets and temperatures are plausible and stable. Stop if the rise stalls or any protection trips; do not make further extensions to conceal faults.

Rollback: restore only the modified file(s) from their printed `.pre-bed-gain-*.bak` backups when the machine is idle, then restart Klipper. No firmware or packaging change is necessary for this hotfix.

## Testing

`python3 test_install.py` exercises edits, backups, idempotency, include handling, config identity, duplicate detection, race rejection, preservation of SAVE_CONFIG and custom settings, and the idle gate. Verified dry-run with the flattened actual 28 Dec 2026 log configuration. Physical validation at 100°C and 105°C remains outstanding.
