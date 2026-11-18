"""The synthetic hive builder must produce files the real `reged` can read and edit."""
import os
import shutil
import subprocess
import tempfile
import unittest

from tests.hive_builder import make_system_hive
from tests.support import PREFIX, needs_reged, read_bytes, reged_export

ADAPTER = "001122334455"
DEVICE = "aabbccddeeff"
KEY = bytes(range(16))


@needs_reged
class SyntheticHiveFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="btsync-test-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.hive = os.path.join(self.tmp, "SYSTEM")

    def build(self, **kw):
        kw.setdefault("keys", {ADAPTER: {DEVICE: KEY}})
        with open(self.hive, "wb") as f:
            f.write(make_system_hive(**kw))

    def test_select_current_and_every_control_set_are_readable(self):
        self.build(current=2, control_sets=3)
        select = reged_export(self.hive, "\\Select", self.tmp)
        self.assertIn('"Current"=dword:00000002', select)
        for n in (1, 2, 3):
            keys = reged_export(self.hive, f"\\ControlSet{n:03d}\\Services\\BTHPORT\\Parameters\\Keys", self.tmp)
            self.assertIn(f"\\ControlSet{n:03d}\\Services\\BTHPORT\\Parameters\\Keys\\{ADAPTER}]", keys)

    def test_classic_key_value_is_exported_as_sixteen_bytes(self):
        self.build()
        text = reged_export(self.hive, "\\ControlSet001\\Services\\BTHPORT\\Parameters\\Keys", self.tmp)
        self.assertIn(f"[{PREFIX}\\ControlSet001\\Services\\BTHPORT\\Parameters\\Keys\\{ADAPTER}]", text)
        self.assertIn(f'"{DEVICE}"=hex:' + ",".join(f"{b:02x}" for b in KEY), text)

    def test_fast_startup_flag_is_stored_in_the_hive(self):
        self.build(hiberboot=1)
        text = reged_export(self.hive, "\\ControlSet001\\Control\\Session Manager\\Power", self.tmp)
        self.assertIn('"HiberbootEnabled"=dword:00000001', text)

    def test_reged_existing_value_edit_changes_only_the_sixteen_key_bytes(self):
        self.build()
        before = read_bytes(self.hive)
        reg = os.path.join(self.tmp, "in.reg")
        new = bytes(range(16, 32))
        with open(reg, "w", newline="\r\n") as f:
            f.write("Windows Registry Editor Version 5.00\n\n"
                    f"[{PREFIX}\\ControlSet001\\Services\\BTHPORT\\Parameters\\Keys\\{ADAPTER}]\n"
                    f'"{DEVICE}"=hex:' + ",".join(f"{b:02x}" for b in new) + "\n")
        # reged exits 2 when it saved a changed hive
        subprocess.run(["reged", "-I", "-C", "-N", self.hive, PREFIX, reg],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        after = read_bytes(self.hive)
        self.assertEqual(len(before), len(after))
        self.assertEqual(before[:4096], after[:4096])
        changed = [i for i, (a, b) in enumerate(zip(before, after)) if a != b]
        self.assertTrue(changed)
        self.assertLessEqual(changed[-1] - changed[0], 15)
        self.assertIn(new, after)

    def test_dirty_hive_has_mismatched_sequence_numbers(self):
        self.build(clean=False)
        h = read_bytes(self.hive)[:12]
        self.assertNotEqual(h[4:8], h[8:12])


if __name__ == "__main__":
    unittest.main()
