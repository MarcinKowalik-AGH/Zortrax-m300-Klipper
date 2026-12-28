import importlib.util
import pathlib
import tempfile
import unittest
from unittest.mock import patch

spec=importlib.util.spec_from_file_location('hotfix_install',pathlib.Path(__file__).with_name('install.py'))
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
BASE='''[m300_mcu]\nallow_heating: True\n[m300_temperature_policy]\nbed_target_max: 105\n[heater_bed]\nheater_pin: PC9\nsensor_pin: PB0\nmax_temp: 120\npid_kp: 61.966\n[extruder]\nheater_pin: PC8\nsensor_pin: PB1\nmax_temp: 310\npid_kp: 15.152\n'''
SAVE='''#*# <---------------------- SAVE_CONFIG ---------------------->\n#*# [bed_mesh default]\n#*# points = 0, 0\n'''
class Test(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.root=pathlib.Path(self.tmp.name)/'printer.cfg'
 def tearDown(self): self.tmp.cleanup()
 def write(self, text): self.root.write_text(text)
 def test_no_sections_insert_before_save_and_preserve_mesh(self):
  self.write(BASE+SAVE); changes=m.plan(self.root);old,new=changes[self.root];self.assertEqual(new.split(b'#*# <')[1],old.split(b'#*# <')[1]);self.assertIn(b'[verify_heater heater_bed]\ncheck_gain_time: 600',new);self.assertIn(b'[verify_heater extruder]\ncheck_gain_time: 40',new);self.assertEqual(self.root.read_bytes(),old);m.apply(changes);self.assertEqual(m.plan(self.root),{});self.assertEqual(len(list(self.root.parent.glob('*.bak'))),1)
 def test_existing_include_preserves_settings_and_comment(self):
  self.write(BASE+'[include thermal.cfg]\n'+SAVE);f=self.root.parent/'thermal.cfg';f.write_text('[verify_heater heater_bed]\ncheck_gain_time: 60 # keep\nheating_gain: 2\nmax_error: 120\nhysteresis: 5\n[verify_heater extruder]\ncheck_gain_time: 45\n');c=m.plan(self.root);self.assertEqual(set(c),{f});self.assertEqual(c[f][1],c[f][0].replace(b'60 # keep',b'600 # keep'))
 def test_preserve_existing_extruder_section(self):
  self.write(BASE+'[verify_heater extruder]\nmax_error: 120\n'+SAVE);new=m.plan(self.root)[self.root][1];self.assertNotIn(b'check_gain_time: 40',new);self.assertIn(b'check_gain_time: 600',new)
 def test_add_missing_bed_option(self):
  self.write(BASE+'[verify_heater heater_bed]\nheating_gain: 2\n'+SAVE);new=m.plan(self.root)[self.root][1];self.assertIn(b'[verify_heater heater_bed]\ncheck_gain_time: 600\nheating_gain: 2',new)
 def test_reject_duplicate(self):
  self.write(BASE+'[verify_heater heater_bed]\n[verify_heater heater_bed]\n');self.assertRaises(ValueError,m.plan,self.root)
 def test_reject_wrong_machine(self):
  self.write(BASE.replace('PC9','PB10'));self.assertRaises(ValueError,m.plan,self.root)
 def test_reject_longer_existing_value(self):
  self.write(BASE+'[verify_heater heater_bed]\ncheck_gain_time: 720\n');self.assertRaises(ValueError,m.plan,self.root)
 def test_refuse_race(self):
  self.write(BASE);c=m.plan(self.root);self.write(BASE+'# modified\n');self.assertRaises(ValueError,m.apply,c)
 def test_crlf(self):
  self.root.write_bytes((BASE+SAVE).replace('\n','\r\n').encode());new=m.plan(self.root)[self.root][1];self.assertNotIn(b'\n',new.replace(b'\r\n',b''));self.assertIn(b'check_gain_time: 600\r\n',new)
 def test_idle_gate(self):
  import io,json
  def status(job='standby',bed=0,state='ready'):
   return io.BytesIO(json.dumps({'result':{'status':{'heater_bed':{'target':bed},'extruder':{'target':0},'print_stats':{'state':job},'webhooks':{'state':state}}}}).encode())
  with patch.object(m.urllib.request,'urlopen',return_value=status()):m.idle_check('http://127.0.0.1:7125')
  for args in [('printing',0,'ready'),('paused',0,'ready'),('standby',100,'ready'),('standby',0,'startup')]:
   with patch.object(m.urllib.request,'urlopen',return_value=status(*args)):self.assertRaises(ValueError,m.idle_check,'http://127.0.0.1:7125')
if __name__=='__main__':unittest.main(verbosity=2)
