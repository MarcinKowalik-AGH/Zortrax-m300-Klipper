"""Pure LLL policy regression cases; no printer required."""
import importlib.util
from pathlib import Path
import unittest

ROOT=Path(__file__).resolve()
# Both source checkout and staged host update.
paths=[ROOT.parents[1]/"payload/m300_lll_policy.py",
       ROOT.parents[3]/"host/klippy/extras/m300_lll_policy.py"]
path=next(p for p in paths if p.is_file())
spec=importlib.util.spec_from_file_location("lll_policy",path)
policy=importlib.util.module_from_spec(spec)
spec.loader.exec_module(policy)

class PolicyTests(unittest.TestCase):
    def test_halls(self):
        d=lambda mask,prev=0: policy.demand(mask,"PB4","PB3","PB2",prev)
        self.assertEqual(d(4),1)
        self.assertEqual(d(1),-1)
        self.assertEqual(d(2),0)
        self.assertEqual(d(3),0)
        self.assertEqual(d(0,1),1)
        self.assertEqual(d(None,1),0)
        with self.assertRaises(ValueError):d(5)

    def test_manual_limits(self):
        self.assertTrue(policy.manual_allowed("IDLE",20,20))
        self.assertTrue(policy.manual_allowed("INSERT",-10,20))
        self.assertFalse(policy.manual_allowed("PRINT",10,20))
        self.assertFalse(policy.manual_allowed("IDLE",float("nan"),20))
        self.assertFalse(policy.manual_allowed("IDLE",21,20))

    def test_chunks(self):
        self.assertEqual(policy.bounded_step(5,1),1)
        self.assertEqual(policy.bounded_step(-.2,1),-.2)
        self.assertEqual(policy.bounded_step(0,1),0)
        with self.assertRaises(ValueError):policy.bounded_step(2,0)

    def test_mdm_net_forward(self):
        m=policy.MotionWindow()
        self.assertFalse(m.observe(True,100,10,15))
        self.assertFalse(m.observe(True,90,10,15))
        self.assertFalse(m.observe(True,114,10,15))
        self.assertTrue(m.observe(True,115,10,15))
        self.assertFalse(m.observe(True,116,11,15))
        self.assertFalse(m.observe(False,150,11,15))
        self.assertFalse(m.observe(True,180,11,15))

if __name__=="__main__":
    unittest.main()
