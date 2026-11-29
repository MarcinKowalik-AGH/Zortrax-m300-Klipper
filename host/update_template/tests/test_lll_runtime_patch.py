"""Regression tests for exact, idempotent and conservative hook migration."""
import sys
import unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from m300_lll_runtime_patch import PATCHES, apply_contexts, patch_runtime

class RuntimePatchTests(unittest.TestCase):
    def test_roundtrip_each_module(self):
        for name,pairs in PATCHES.items():
            text='\n# unrelated release lines\n'.join(a for a,_ in pairs)
            new,count=apply_contexts(text,pairs,name)
            self.assertEqual(count,len(pairs))
            self.assertEqual(apply_contexts(new,pairs,name),(new,0))
            for a,b in reversed(pairs):
                new=new.replace(b,a,1)
            self.assertEqual(new,text)

    def test_ambiguous_context_rejected(self):
        a,b=PATCHES['m300_menu.py'][0]
        with self.assertRaises(ValueError):
            apply_contexts(a+'\n'+a,[(a,b)],'m300_menu.py')

    def test_changed_context_rejected(self):
        a,b=PATCHES['m300_menu.py'][0]
        with self.assertRaises(ValueError):
            apply_contexts(a.replace('M300_LOAD','CHANGED'),[(a,b)],'m300_menu.py')

    def test_mixed_old_new_rejected(self):
        a,b=PATCHES['m300_print_control.py'][0]
        with self.assertRaises(ValueError):
            apply_contexts(a+'\n'+b,[(a,b)],'m300_print_control.py')

    def test_no_missing_module(self):
        with self.assertRaises(ValueError):patch_runtime('m300_menu.py',None)

    def test_current_source(self):
        root=Path(__file__).resolve().parents[3]
        for name in PATCHES:
            path=root/'host/klippy/extras'/name
            if path.exists():
                source=path.read_bytes()
                result,report=patch_runtime(name,source)
                self.assertEqual(result,source)
                self.assertEqual(report['hooks_added'],0)

if __name__=='__main__':unittest.main()
