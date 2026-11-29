"""Conservative optional config layout migration regression tests."""
import sys
from pathlib import Path
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import m300_optional_config as opt

class LayoutTest(unittest.TestCase):
    def setUp(self):
        self.p=Path('/test/printer.cfg')
        self.files={self.p:b'[mcu]\nserial: /dev/ttyS2\n[include m300_services.cfg]\n[include m300_operations.cfg]\n#*# <--- SAVE_CONFIG --->\n#*# [bed_mesh test]\n#*# points = 0,0\n',
                    self.p.parent/'m300_services.cfg':b'[m300_sd]\nspi_speed: 1000000\n[m300_print_control]\npark_x: 300\n',
                    self.p.parent/'m300_operations.cfg':b'[m300_sd]\n\n[m300_print_control]\npark_x: 300\n\n[gcode_macro M300_LOAD]\ngcode:\n    LOAD_FILAMENT\n'}
    def test_modes(self):
        for mode,count in [('none',0),('buffer',2),('mdm',2),('both',3),('preserve',0)]:
            plan,report=opt.plan(self.p,self.files.__getitem__,mode)
            self.assertEqual(len(report['active_optional_includes']),count)
            self.assertEqual(report['removed_duplicate_sections'],['m300_print_control','m300_sd'])
            self.assertEqual(opt.split_saved(plan[self.p])[1],opt.split_saved(self.files[self.p])[1])
            self.assertEqual(plan[self.p.parent/'m300_operations.cfg'],b'[gcode_macro M300_LOAD]\ngcode:\n    LOAD_FILAMENT\n')
            merged={**self.files,**plan}
            again,_=opt.plan(self.p,merged.__getitem__,mode)
            self.assertEqual(plan,again)
    def test_conflict(self):
        self.files[self.p.parent/'m300_operations.cfg']=b'[m300_print_control]\npark_x: 299\n'
        with self.assertRaises(ValueError):opt.plan(self.p,self.files.__getitem__,'both')
    def test_preserve(self):
        plan,_=opt.plan(self.p,self.files.__getitem__,'both')
        merged={**self.files,**plan}
        again,report=opt.plan(self.p,merged.__getitem__,'preserve')
        self.assertEqual(plan,again)
        self.assertEqual(len(report['active_optional_includes']),3)
if __name__=='__main__':unittest.main()
