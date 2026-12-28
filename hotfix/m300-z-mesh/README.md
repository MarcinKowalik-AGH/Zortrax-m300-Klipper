# M300 Classic: bounded Z mesh travel (field candidate)

28 December 2026. A print aborted with `Move out of range: 293.102 142.180 -0.007 [68.047]`. Simultaneous heating succeeded at bed target 100°C and nozzle target 255°C; at the last pre-error sample the measured temperatures were 100.4°C and 254.7°C. The recorded active profile `m300_pads` is 61×61 (min/max correction -0.379463/+0.032555 mm). Its bilinear correction at the failed XY is -0.2065985 mm. A nominal 0.2 mm layer therefore commands Z=-0.0065985 mm, matching the reported position. The current native production axis has `position_min: 0`, `position_max: 300`.

R2 restores the previously user-qualified November 11 geometry in this field configuration: `[stepper_z] position_min: -0.5` and `[m300_calibration] approach_distance: 6.5` (from 6.0). `safe_z: 5` and `probe_search_margin: 1` are verified and preserved. Historical opt-in migration `M300-FIRST-PRINT-Z-20261111` also changed contact release clearance to 2 mm; R2 deliberately retains the current working 5 mm release instead of altering G28 for a mesh printing error. See prior commit bafe0dd8 and beta.24 commit 89c04d4f. The native nozzle-contact reference remains Z=0, the bed Z travel maximum remains 300 mm, the saved mesh, XYZ calibration, PID, 600/40 s heater verification, LLL and MCU firmware are untouched. The installer refuses a non-native or non-production Z profile, a nonzero existing lower bound other than -0.5, or ambiguous config sections. It checks idle and zero heater targets before writing, creates backups, and does not issue movement or restart commands.

A negative **coordinate** is justified by the measured mesh offset, not permission to drive the nozzle into a bed. The lower limit is global; a manual negative Z move without an active valid mesh can cause contact or damage. Confirm that the mesh and nozzle contact reference still correspond to the physical bed. Do not manually command negative Z with the mesh cleared. Supervise homing and the first layer, stop immediately if the nozzle contacts/scrapes the plate or extrusion is abnormal. Do not resume the failed print; remove any printed residue after cooling and start from the beginning.

```sh
python3 install.py           # dry-run diff
python3 install.py --apply   # idle, zero heater targets, backup and verify
```

Then use `FIRMWARE_RESTART` when safe and verify the live `stepper_z.position_min`. If the new configuration is unsuitable, restore the printed `.pre-z-mesh-*.bak` backup after stopping and cooling the printer, then restart Klipper. No firmware flash necessary.

Validation: 14 local unit tests including numerical replay, exact config change, include handling, preserving saved data and thermal settings, invalid profile rejection, race checks and idle gate; dry run on the flattened log configuration. Physical validation remains open.
