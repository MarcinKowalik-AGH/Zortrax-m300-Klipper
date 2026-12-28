"""Offline regression tests for M300 active configuration migration."""
import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import install

class ActiveConfigGuardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = pathlib.Path(self.temp.name)
        self.config = self.root / 'printer.cfg'
        self.services = self.root / 'services.cfg'
        self.backup = self.root / 'printer-backup.cfg'
        self.saved = '#*# <---------------------- SAVE_CONFIG ---------------------->\n#*# [bed_mesh test]\n#*# points = -0.2, 0.1\n'
        self.main = ('[m300_mcu]\nnative_control: True\n[stepper_z]\nposition_min: -0.5\n'
                     'position_max: 300\n[include services.cfg]\n'
                     '[verify_heater heater_bed]\ncheck_gain_time: 600\n'
                     '[verify_heater extruder]\ncheck_gain_time: 40\n' + self.saved)
        self.service = ('[m300_calibration]\nsafe_z: 5\nprobe_search_margin: 1\n'
                        'approach_distance: 6.5\n[m300_motion]\nmode: native\nz_contact_clearance: 5\n')
        self.config.write_text(self.main)
        self.services.write_text(self.service)
        self.backup.write_text('[stepper_z]\nposition_min: 0\n')
        self.original = {self.config: self.main, self.services: self.service}

    def guard(self, desired, **kwargs):
        install.preserve_active_config(desired, self.config, self.original, **kwargs)
        return desired

    def test_correct_split_config_is_idempotent(self):
        desired = {p: t.encode() for p, t in self.original.items()}
        before = dict(desired)
        self.assertEqual(self.guard(desired), before)

    def test_migration_regression_repaired_before_apply(self):
        desired = {self.config: self.main.replace('-0.5', '0').replace('600', '60').replace('40', '20').encode(),
                   self.services: self.service.replace('6.5', '6.0').encode()}
        self.guard(desired)
        self.assertEqual(desired[self.config].decode(), self.main)
        self.assertEqual(desired[self.services].decode(), self.service)
        self.assertEqual(self.config.read_text(), self.main)
        self.assertEqual(self.backup.read_text(), '[stepper_z]\nposition_min: 0\n')
        self.assertEqual(self.guard(desired), desired)

    def test_relocated_planned_include_and_heater(self):
        new = self.root / 'new-services.cfg'
        desired = {self.config: self.main.replace('services.cfg', 'new-services.cfg').encode(),
                   new: self.service.replace('6.5', '6.0').encode()}
        self.guard(desired)
        self.assertEqual(desired[new].decode(), self.service)
        self.assertFalse(new.exists())
        self.assertTrue(desired[self.config].decode().endswith(self.saved))

    def test_fresh_zero_min_does_not_inherit_600_seconds_or_negative_limit(self):
        self.original = {self.config: self.main.split('[verify_heater heater_bed]')[0].replace('-0.5', '0')+self.saved,
                         self.services: self.service.replace('6.5', '6.0')}
        desired = {p: t.encode() for p,t in self.original.items()}
        before = dict(desired)
        self.assertEqual(self.guard(desired), before)

    def test_unknown_geometry_is_not_silently_extended(self):
        self.original[self.config] = self.main.replace('-0.5', '-2')
        desired = {p: t.encode() for p,t in self.original.items()}
        with self.assertRaisesRegex(ValueError, 'review geometry'):
            self.guard(desired)

    def test_missing_protected_section_is_refused(self):
        desired = {self.config: self.main.replace('[verify_heater heater_bed]\ncheck_gain_time: 600\n','').encode(),
                   self.services: self.service.encode()}
        with self.assertRaisesRegex(ValueError, 'remove active section'):
            self.guard(desired)

    def test_explicit_z_opt_in_is_not_reverted(self):
        self.original[self.config] = self.main.replace('-0.5','0')
        desired = {self.config: self.main.encode(), self.services: self.service.encode()}
        before = dict(desired)
        self.assertEqual(self.guard(desired, qualified_first_print_z=True), before)
