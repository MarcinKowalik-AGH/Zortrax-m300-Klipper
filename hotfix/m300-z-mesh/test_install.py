import importlib.util
import pathlib
import tempfile
import unittest
from unittest.mock import patch

spec=importlib.util.spec_from_file_location('z_install',pathlib.Path(__file__).with_name('install.py'))
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
BASE='''[m300_mcu]\nallow_motion: True\n[m300_temperature_policy]\nbed_target_max: 105\n[m300_motion]\nmode: native\n[m300_calibration]\nsafe_z: 5\nprobe_search_margin: 1\napproach_distance: 6.0\n[m300_pad_mesh]\nmax_bed_span: 0.8\n[probe]\nz_offset: 0.0\n[stepper_x]\nposition_min: 0\n[stepper_y]\nposition_min: 0\n[stepper_z]\nstep_pin: PB7\nendstop_pin: probe:z_virtual_endstop\nposition_min: 0 # preserve\nposition_max: 300.0\n[verify_heater heater_bed]\ncheck_gain_time: 600\n[verify_heater extruder]\ncheck_gain_time: 40\n'''
SAVE='''#*# <---------------------- SAVE_CONFIG ---------------------->\n#*# [bed_mesh m300_pads]\n#*# points = 0, 0\n'''
class Test(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.root=pathlib.Path(self.tmp.name)/'printer.cfg'
 def tearDown(self): self.tmp.cleanup()
 def write(self, text): self.root.write_text(text)
 def test_exact_change_and_backup(self):
  self.write(BASE+SAVE);c=m.plan(self.root);old,new=c[self.root];self.assertEqual(new,old.replace(b'position_min: 0 # preserve',b'position_min: -0.5 # preserve').replace(b'approach_distance: 6.0',b'approach_distance: 6.5'));self.assertEqual(self.root.read_bytes(),old);m.apply(c);self.assertEqual(m.plan(self.root),{});self.assertEqual(len(list(self.root.parent.glob('*.bak'))),1)
 def test_existing_include(self):
  first,z=BASE.split('[stepper_z]');block,rest=z.split('[verify_heater heater_bed]');self.write(first+'[include z.cfg]\n[verify_heater heater_bed]'+rest+SAVE);p=self.root.parent/'z.cfg';p.write_text('[stepper_z]'+block);c=m.plan(self.root);self.assertEqual(set(c),{p,self.root});self.assertEqual(c[self.root][1],c[self.root][0].replace(b'approach_distance: 6.0',b'approach_distance: 6.5'));self.assertEqual(c[p][1],c[p][0].replace(b'position_min: 0 # preserve',b'position_min: -0.5 # preserve'))
 def test_reject_commissioning(self):
  self.write(BASE.replace('300.0','30.0'));self.assertRaises(ValueError,m.plan,self.root)
 def test_reject_non_native(self):
  self.write(BASE.replace('mode: native','mode: lab'));self.assertRaises(ValueError,m.plan,self.root)
 def test_reject_wrong_probe(self):
  self.write(BASE.replace('probe:z_virtual_endstop','PA1'));self.assertRaises(ValueError,m.plan,self.root)
 def test_reject_existing_nonzero(self):
  self.write(BASE.replace('0 # preserve','-1 # preserve'));self.assertRaises(ValueError,m.plan,self.root)
 def test_duplicate(self):
  self.write(BASE+'[stepper_z]\nposition_min: 0\n');self.assertRaises(ValueError,m.plan,self.root)
 def test_race(self):
  self.write(BASE);c=m.plan(self.root);self.write(BASE+'# modified\n');self.assertRaises(ValueError,m.apply,c)
 def test_crlf(self):
  self.root.write_bytes((BASE+SAVE).replace('\n','\r\n').encode());new=m.plan(self.root)[self.root][1];self.assertNotIn(b'\n',new.replace(b'\r\n',b''))
 def test_log_mesh_replay(self):
  x,y=293.102,142.180
  gx=(x-21)/278*60;gy=(y-21)/278*60
  a,b=gx-int(gx),gy-int(gy)
  z=(1-b)*((1-a)*-.173626+a*-.218673)+b*((1-a)*-.175062+a*-.220109)
  physical=.2+z
  self.assertAlmostEqual(physical,-.0065985,places=6)
  self.assertLess(physical,0);self.assertGreaterEqual(physical,m.Z_MIN)
  self.assertGreaterEqual(.2-.379463,m.Z_MIN)
 def test_already_z_fixed_still_restores_calibration(self):
  self.write(BASE.replace('position_min: 0 # preserve','position_min: -0.5 # preserve')+SAVE)
  old,new=m.plan(self.root)[self.root];self.assertEqual(new,old.replace(b'approach_distance: 6.0',b'approach_distance: 6.5'))
 def test_reject_custom_approach(self):
  self.write(BASE.replace('approach_distance: 6.0','approach_distance: 7.0'));self.assertRaises(ValueError,m.plan,self.root)
 def test_reject_autosave_conflict(self):
  self.write(BASE+SAVE+'#*# [stepper_z]\n#*# position_min = 0\n');self.assertRaises(ValueError,m.plan,self.root)
 def test_idle_gate(self):
  import io,json
  def status(job='standby',bed=0,state='ready'):
   return io.BytesIO(json.dumps({'result':{'status':{'heater_bed':{'target':bed},'extruder':{'target':0},'print_stats':{'state':job},'webhooks':{'state':state}}}}).encode())
  with patch.object(m.urllib.request,'urlopen',return_value=status()):m.idle_check('http://127.0.0.1:7125')
  for args in [('printing',0,'ready'),('paused',0,'ready'),('standby',100,'ready'),('standby',0,'startup')]:
   with patch.object(m.urllib.request,'urlopen',return_value=status(*args)):self.assertRaises(ValueError,m.idle_check,'http://127.0.0.1:7125')
if __name__=='__main__':unittest.main(verbosity=2)
