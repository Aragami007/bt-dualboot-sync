"""Tests for win_patch structural mapping, reged rehearsal validation, and fail-closed guards."""
import os
import shutil
import struct
import tempfile
import unittest

from tests.hive_builder import Key, REG_BINARY, binary, build_hive, dword, make_system_hive, sz
from tests.support import PREFIX, TOOL_PATH, needs_reged, read_bytes

ADAPTER_1 = "00:11:22:33:44:55"
ADAPTER_2 = "66:77:88:99:aa:bb"
DEVICE_1 = "aa:bb:cc:dd:ee:ff"
DEVICE_2 = "11:22:33:44:55:66"
KEY_OLD_1 = bytes(range(16))
KEY_NEW_1 = bytes(range(16, 32))
KEY_OLD_2 = bytes(range(32, 48))
KEY_NEW_2 = bytes(range(48, 64))


def _recompute_header_checksum(buf):
    x = 0
    for (v,) in struct.iter_unpack("<I", bytes(buf[:0x1FC])):
        x ^= v
    struct.pack_into("<I", buf, 0x1FC, x)


def _patch_vk_in_hive(raw, value_name, new_data_len=None, new_data_off=None, new_type=None, new_data_cell_size=None):
    """Mutate a specific vk cell (and optionally its data cell) inside synthetic regf bytes."""
    buf = bytearray(raw)
    needle = value_name.encode("ascii")
    idx = 0x1000
    while True:
        pos = buf.find(b"vk", idx)
        if pos == -1:
            raise AssertionError(f"vk {value_name!r} not found")
        if pos >= 0x1004 and pos + 0x14 + len(needle) <= len(buf):
            name_len, data_len, data_off, data_type, flags, _ = struct.unpack_from("<HIIIHH", buf, pos + 2)
            if name_len == len(needle) and buf[pos + 0x14 : pos + 0x14 + name_len] == needle:
                if new_data_len is not None:
                    data_len = new_data_len
                if new_data_off is not None:
                    data_off = new_data_off
                if new_type is not None:
                    data_type = new_type
                struct.pack_into("<III", buf, pos + 4, data_len, data_off, data_type)
                if new_data_cell_size is not None and not (data_len & 0x80000000):
                    struct.pack_into("<i", buf, 0x1000 + data_off, new_data_cell_size)
                return bytes(buf)
        idx = pos + 2


class StructuralHiveMappingTests(unittest.TestCase):
    def setUp(self):
        import win_patch  # noqa: F401
        self.wp = win_patch

    def test_maps_exact_payload_offsets_across_controlsets_and_adapters(self):
        keys = {
            "001122334455": {
                "aabbccddeeff": KEY_OLD_1,
                "998877665544": {"EDID": bytes(range(8))},
            },
            "66778899aabb": {
                "112233445566": KEY_OLD_2,
            },
        }
        raw = make_system_hive(current=2, control_sets=3, keys=keys)
        descs, fp = self.wp.map_hive_targets(
            raw,
            [(ADAPTER_1, DEVICE_1, KEY_NEW_1), (ADAPTER_2, DEVICE_2, KEY_NEW_2)],
        )
        self.assertEqual(len(descs), 2)
        d1, d2 = descs
        self.assertEqual(d1.control_set, "ControlSet002")
        self.assertEqual(d1.adapter, "001122334455")
        self.assertEqual(d1.device, "aabbccddeeff")
        self.assertEqual(d1.old_bytes, KEY_OLD_1)
        self.assertEqual(d1.new_bytes, KEY_NEW_1)
        self.assertGreaterEqual(d1.vk_offset, 0x1020)
        self.assertGreaterEqual(d1.payload_offset, 0x1020)
        self.assertEqual(raw[d1.payload_offset : d1.payload_offset + 16], KEY_OLD_1)

        self.assertEqual(d2.control_set, "ControlSet002")
        self.assertEqual(d2.adapter, "66778899aabb")
        self.assertEqual(d2.device, "112233445566")
        self.assertEqual(raw[d2.payload_offset : d2.payload_offset + 16], KEY_OLD_2)
        self.assertNotEqual(d1.payload_offset, d2.payload_offset)

        # Mutating targeted payloads must leave untouched_fingerprint identical
        patched = bytearray(raw)
        patched[d1.payload_offset : d1.payload_offset + 16] = KEY_NEW_1
        patched[d2.payload_offset : d2.payload_offset + 16] = KEY_NEW_2
        self.assertEqual(fp, self.wp.untouched_fingerprint(bytes(patched), descs))

        # Mutating 1 byte outside targeted payloads must change untouched_fingerprint
        corrupted = bytearray(patched)
        corrupted[4096 + 8] ^= 0x01
        self.assertNotEqual(fp, self.wp.untouched_fingerprint(bytes(corrupted), descs))

    def test_rejects_corrupt_header_dirty_seq_and_bad_hbin(self):
        raw = make_system_hive(keys={"001122334455": {"aabbccddeeff": KEY_OLD_1}})
        targets = [(ADAPTER_1, DEVICE_1, KEY_NEW_1)]

        with self.subTest("too short"):
            with self.assertRaises(self.wp.PatchError):
                self.wp.map_hive_targets(raw[:2048], targets)

        with self.subTest("bad magic"):
            bad = bytearray(raw)
            bad[0:4] = b"NOPE"
            with self.assertRaises(self.wp.PatchError):
                self.wp.map_hive_targets(bytes(bad), targets)

        with self.subTest("bad checksum"):
            bad = bytearray(raw)
            bad[0x1FC] ^= 0xFF
            with self.assertRaises(self.wp.PatchError):
                self.wp.map_hive_targets(bytes(bad), targets)

        with self.subTest("dirty sequence numbers"):
            dirty = make_system_hive(keys={"001122334455": {"aabbccddeeff": KEY_OLD_1}}, clean=False)
            with self.assertRaises(self.wp.PatchError):
                self.wp.map_hive_targets(dirty, targets)

        with self.subTest("compressed or corrupt hbin magic"):
            bad = bytearray(raw)
            bad[0x1000:0x1004] = b"comp"
            with self.assertRaises(self.wp.PatchError):
                self.wp.map_hive_targets(bytes(bad), targets)

        with self.subTest("hbins_size mismatch with EOF"):
            with self.assertRaises(self.wp.PatchError):
                self.wp.map_hive_targets(raw + b"\x00" * 16, targets)

    def test_rejects_missing_controlset_missing_value_wrong_type_and_unsupported_layouts(self):
        raw = make_system_hive(keys={"001122334455": {"aabbccddeeff": KEY_OLD_1}})
        targets = [(ADAPTER_1, DEVICE_1, KEY_NEW_1)]

        with self.subTest("missing target device"):
            with self.assertRaises(self.wp.PatchError):
                self.wp.map_hive_targets(raw, [(ADAPTER_1, DEVICE_2, KEY_NEW_1)])

        with self.subTest("missing target adapter"):
            with self.assertRaises(self.wp.PatchError):
                self.wp.map_hive_targets(raw, [(ADAPTER_2, DEVICE_1, KEY_NEW_1)])

        with self.subTest("missing active ControlSet"):
            bad_sel = make_system_hive(current=9, control_sets=1, keys={"001122334455": {"aabbccddeeff": KEY_OLD_1}})
            with self.assertRaises(self.wp.PatchError):
                self.wp.map_hive_targets(bad_sel, targets)

        with self.subTest("missing Select key"):
            root = Key("ROOT", children=[Key("ControlSet001")])
            with self.assertRaises(self.wp.PatchError):
                self.wp.map_hive_targets(build_hive(root), targets)

        with self.subTest("wrong value type REG_SZ"):
            bad_type = _patch_vk_in_hive(raw, "aabbccddeeff", new_type=1)
            with self.assertRaises(self.wp.PatchError):
                self.wp.map_hive_targets(bad_type, targets)

        with self.subTest("inline <=4 byte value"):
            inline = _patch_vk_in_hive(raw, "aabbccddeeff", new_data_len=0x80000004, new_data_off=0x11223344)
            with self.assertRaises(self.wp.PatchError):
                self.wp.map_hive_targets(inline, targets)

        with self.subTest("non-16-byte 8-byte value"):
            short_val = make_system_hive(keys={"001122334455": {"aabbccddeeff": bytes(range(8))}})
            with self.assertRaises(self.wp.PatchError):
                self.wp.map_hive_targets(short_val, targets)

        with self.subTest("big-data / >16344 byte length"):
            big_val = _patch_vk_in_hive(raw, "aabbccddeeff", new_data_len=20000)
            with self.assertRaises(self.wp.PatchError):
                self.wp.map_hive_targets(big_val, targets)

        with self.subTest("unallocated data cell"):
            unalloc = _patch_vk_in_hive(raw, "aabbccddeeff", new_data_cell_size=24)
            with self.assertRaises(self.wp.PatchError):
                self.wp.map_hive_targets(unalloc, targets)

        with self.subTest("truncated data cell size < 20"):
            trunc = _patch_vk_in_hive(raw, "aabbccddeeff", new_data_cell_size=-16)
            with self.assertRaises(self.wp.PatchError):
                self.wp.map_hive_targets(trunc, targets)

        with self.subTest("aliased data cell across two targets"):
            raw2 = make_system_hive(keys={"001122334455": {"aabbccddeeff": KEY_OLD_1, "112233445566": KEY_OLD_2}})
            descs, _ = self.wp.map_hive_targets(raw2, [(ADAPTER_1, DEVICE_1, KEY_NEW_1)])
            alias_rel_off = (descs[0].payload_offset - 4) - 0x1000
            aliased = _patch_vk_in_hive(raw2, "112233445566", new_data_off=alias_rel_off)
            with self.assertRaises(self.wp.PatchError):
                self.wp.map_hive_targets(aliased, [(ADAPTER_1, DEVICE_1, KEY_NEW_1), (ADAPTER_1, DEVICE_2, KEY_NEW_2)])


@needs_reged
class RegedRehearsalAndInPlacePatchTests(unittest.TestCase):
    def setUp(self):
        import win_patch
        self.wp = win_patch
        self.tmp = tempfile.mkdtemp(prefix="btsync-wp-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.hive = os.path.join(self.tmp, "SYSTEM")

    def _write_hive(self, raw):
        with open(self.hive, "wb") as f:
            f.write(raw)

    def test_rehearsal_and_in_place_patch_across_multi_adapter_and_controlsets(self):
        partial_new = KEY_OLD_1[:8] + bytes(range(0xA0, 0xA8))
        keys = {
            "001122334455": {
                "aabbccddeeff": KEY_OLD_1,
                "998877665544": {"EDID": bytes(range(8))},
            },
            "66778899aabb": {
                "112233445566": KEY_OLD_2,
            },
        }
        raw = make_system_hive(current=2, control_sets=3, keys=keys)
        self._write_hive(raw)
        before_stat = os.stat(self.hive)

        res = self.wp.rehearse_patch(
            self.hive,
            [(ADAPTER_1, DEVICE_1, partial_new), (ADAPTER_2, DEVICE_2, KEY_NEW_2)],
        )
        self.assertEqual(res.control_set, "ControlSet002")
        self.assertEqual(res.hive_size, len(raw))
        self.assertEqual(len(res.descriptors), 2)
        # 8 changed bytes in device 1 + 16 changed bytes in device 2 = 24
        self.assertEqual(res.changed_byte_count, 24)
        # Original file untouched by rehearsal
        self.assertEqual(read_bytes(self.hive), raw)

        # Apply in-place patch and verify inode, header, seq numbers, untouched bytes, and read-back
        self.wp.apply_in_place_patch(self.hive, res)
        after = read_bytes(self.hive)
        after_stat = os.stat(self.hive)
        self.assertEqual(before_stat.st_ino, after_stat.st_ino)
        self.assertEqual(len(raw), len(after))
        self.assertEqual(raw[:4096], after[:4096])
        self.assertEqual(after[4:8], after[8:12])
        self.assertEqual(res.untouched_sha256, self.wp.untouched_fingerprint(after, res.descriptors))

        # Verify reged full export shows ONLY ControlSet002 targeted keys changed, ControlSet001/003 untouched
        import subprocess
        out_reg = os.path.join(self.tmp, "verify.reg")
        subprocess.run(["reged", "-x", self.hive, PREFIX, "\\", out_reg], check=True,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        parsed = self.wp.parse_full_reg_export(open(out_reg, encoding="utf-8").read(), PREFIX)
        cs2_a1 = f"{PREFIX}\\ControlSet002\\Services\\BTHPORT\\Parameters\\Keys\\001122334455".lower()
        cs1_a1 = f"{PREFIX}\\ControlSet001\\Services\\BTHPORT\\Parameters\\Keys\\001122334455".lower()
        self.assertEqual(self.wp.parse_reg_hex_16(parsed[cs2_a1]["aabbccddeeff"]), partial_new)
        self.assertEqual(self.wp.parse_reg_hex_16(parsed[cs1_a1]["aabbccddeeff"]), KEY_OLD_1)

    def test_validate_rehearsal_bytes_rejects_length_header_and_out_of_range_edits(self):
        raw = make_system_hive(keys={"001122334455": {"aabbccddeeff": KEY_OLD_1}})
        descs, _ = self.wp.map_hive_targets(raw, [(ADAPTER_1, DEVICE_1, KEY_NEW_1)])
        valid = bytearray(raw)
        valid[descs[0].payload_offset : descs[0].payload_offset + 16] = KEY_NEW_1

        # Valid pass
        self.wp.validate_rehearsal_bytes(raw, bytes(valid), descs)

        with self.subTest("length change"):
            with self.assertRaises(self.wp.PatchError):
                self.wp.validate_rehearsal_bytes(raw, bytes(valid) + b"\x00", descs)

        with self.subTest("header block modified"):
            bad = bytearray(valid)
            bad[0x40] ^= 0x01
            _recompute_header_checksum(bad)
            with self.assertRaises(self.wp.PatchError):
                self.wp.validate_rehearsal_bytes(raw, bytes(bad), descs)

        with self.subTest("out of range byte modified"):
            bad = bytearray(valid)
            bad_off = 4096 + 32
            if descs[0].payload_offset <= bad_off < descs[0].payload_offset + 16:
                bad_off += 32
            bad[bad_off] ^= 0x01
            with self.assertRaises(self.wp.PatchError):
                self.wp.validate_rehearsal_bytes(raw, bytes(bad), descs)

        with self.subTest("target not updated to new_bytes"):
            with self.assertRaises(self.wp.PatchError):
                self.wp.validate_rehearsal_bytes(raw, raw, descs)

    def test_rejects_malformed_partial_exports_and_extra_export_diffs(self):
        raw = make_system_hive(current=1, control_sets=2, keys={"001122334455": {"aabbccddeeff": KEY_OLD_1}})
        self._write_hive(raw)

        import subprocess

        def make_fake_runner(mode):
            def runner(cmd, **kw):
                if cmd[0] == "reged" and "-x" in cmd:
                    out_file = cmd[-1]
                    res = subprocess.run(cmd, check=False, text=True, stdin=subprocess.DEVNULL,
                                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                    if mode == "export_fail":
                        return subprocess.CompletedProcess(cmd, 1, "", "boom")
                    if mode == "empty_export":
                        open(out_file, "w").write("")
                        return subprocess.CompletedProcess(cmd, 0, "", "")
                    if mode == "bad_header":
                        open(out_file, "w").write("NOT A REG FILE\n")
                        return subprocess.CompletedProcess(cmd, 0, "", "")
                    if mode == "truncated_section":
                        txt = open(out_file, encoding="utf-8").read()
                        open(out_file, "w").write(txt + "\n[HKEY_LOCAL_MACHINE\\SYSTEM\\Broken\n")
                        return subprocess.CompletedProcess(cmd, 0, "", "")
                    if mode == "truncated_continuation":
                        txt = open(out_file, encoding="utf-8").read()
                        open(out_file, "w").write(txt + '"Extra"=hex:00,01,\\\n')
                        return subprocess.CompletedProcess(cmd, 0, "", "")
                    if mode == "extra_value_diff" and "work" in cmd[2]:
                        txt = open(out_file, encoding="utf-8").read()
                        txt = txt.replace('"HiberbootEnabled"=dword:00000000', '"HiberbootEnabled"=dword:00000001', 1)
                        open(out_file, "w").write(txt)
                    return res
                return subprocess.run(cmd, check=False, text=True, stdin=subprocess.DEVNULL,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            return runner

        for mode in ("export_fail", "empty_export", "bad_header", "truncated_section",
                     "truncated_continuation", "extra_value_diff"):
            with self.subTest(mode=mode):
                with self.assertRaises(self.wp.PatchError):
                    self.wp.rehearse_patch(
                        self.hive,
                        [(ADAPTER_1, DEVICE_1, KEY_NEW_1)],
                        run_fn=make_fake_runner(mode),
                    )

    def test_live_in_place_writer_uses_win_patch_and_safety_gates(self):
        src = open(TOOL_PATH, encoding="utf-8").read()
        self.assertIn("win_patch", src)
        self.assertIn("rehearse_patch", src)
        self.assertIn("apply_in_place_patch", src)
        self.assertIn("evaluate_windows_safety", src)
        self.assertNotIn(".btsync-new", src)
        self.assertNotIn("os.replace(tmp_dst, wm.hive)", src)

    def test_apply_in_place_patch_refuses_modified_hive(self):
        raw = make_system_hive(keys={"001122334455": {"aabbccddeeff": KEY_OLD_1}})
        self._write_hive(raw)
        res = self.wp.rehearse_patch(self.hive, [(ADAPTER_1, DEVICE_1, KEY_NEW_1)])
        # Mutate an unrelated byte on disk after rehearsal
        mut = bytearray(raw)
        mut[4096 + 12] ^= 0xFF
        self._write_hive(bytes(mut))
        with self.assertRaises(self.wp.PatchError):
            self.wp.apply_in_place_patch(self.hive, res)
        self.assertEqual(read_bytes(self.hive), bytes(mut))


class VerifyNtfsPatchScriptTests(unittest.TestCase):
    SCRIPT_PATH = os.path.join(os.path.dirname(TOOL_PATH), "scripts", "verify_ntfs_patch.py")

    def test_self_test_runs_unprivileged_and_verifies_in_place_patch(self):
        import subprocess, sys
        r = subprocess.run([sys.executable, self.SCRIPT_PATH, "--self-test"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, msg=r.stdout + "\n" + r.stderr)
        self.assertIn("PASS", r.stdout)
        self.assertIn("inode", r.stdout.lower())

    def test_real_loop_mount_mode_fails_closed_without_root(self):
        if os.geteuid() == 0:
            self.skipTest("running as root; non-root guard not applicable")
        import subprocess, sys
        r = subprocess.run([sys.executable, self.SCRIPT_PATH], capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        combined = (r.stdout + "\n" + r.stderr).lower()
        self.assertIn("root", combined)

    def test_identity_verifier_checks_inode_mode_size_security_and_ignores_timestamps(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("verify_ntfs_patch", self.SCRIPT_PATH)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        mft = {
            "inode": 64,
            "mft_seq": 1,
            "nlink": 1,
            "file_attributes": "ARCHIVE (0x00000020)",
            "security_id": "256",
            "security_descriptor": None,
            "data_size": 12288,
        }
        base = {"ino": 42, "mode": 0o100640, "uid": 0, "gid": 0, "size": 12288, "nlink": 1,
                "xattrs": {"system.ntfs_acl": b"\x01\x02"}, "secaudit": "Posix descriptor: mode 0640",
                "mft_record": mft, "mtime_ns": 100}
        same_except_time = dict(base, mtime_ns=999999)
        mod.assert_identity_preserved(base, same_except_time)

        # Missing security evidence (None == None) must fail closed when require_security=True
        for missing_field in ("secaudit", "mft_record"):
            with self.subTest(missing=missing_field):
                no_sec_before = dict(base, **{missing_field: None})
                no_sec_after = dict(base, **{missing_field: None})
                with self.assertRaises(RuntimeError):
                    mod.assert_identity_preserved(no_sec_before, no_sec_after)

        for field, bad_val in [("ino", 43), ("mode", 0o100644), ("size", 12289),
                               ("xattrs", {"system.ntfs_acl": b"\x01\x03"}),
                               ("secaudit", "CHANGED"),
                               ("mft_record", dict(mft, security_id="999"))]:
            with self.subTest(field=field):
                bad = dict(base)
                bad[field] = bad_val
                with self.assertRaises(RuntimeError):
                    mod.assert_identity_preserved(base, bad)

    def test_secaudit_and_ntfsinfo_parsers_fail_closed_on_errors(self):
        import importlib.util, subprocess
        spec = importlib.util.spec_from_file_location("verify_ntfs_patch", self.SCRIPT_PATH)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        # ntfssecaudit exits 0 even when it prints "Command failed" + "This is only possible as root"
        fake_fail = subprocess.CompletedProcess(
            ["ntfssecaudit", "-v", "img", "/SYSTEM"],
            0,
            "ntfssecaudit 1.5.0 : NTFS security data auditing\nCommand failed\n",
            "This is only possible as root\n",
        )
        with self.assertRaises(RuntimeError):
            mod.validate_secaudit_result(fake_fail)

        with self.assertRaises(RuntimeError):
            mod.parse_ntfsinfo_record("Dumping Inode 64 (0x40)\nEnd of inode reached\n")

    def test_mount_ntfs_never_falls_back_to_bare_rw_without_acl_or_permissions(self):
        import importlib.util, subprocess
        spec = importlib.util.spec_from_file_location("verify_ntfs_patch", self.SCRIPT_PATH)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        calls = []
        orig_run = mod._run
        try:
            def fake_run(cmd, check=True):
                calls.append(cmd)
                return subprocess.CompletedProcess(cmd, 1, "", "mount failed")
            mod._run = fake_run
            with self.assertRaises(RuntimeError):
                mod._mount_ntfs("/tmp/fake.img", "/tmp/mnt", "auto")
        finally:
            mod._run = orig_run

        self.assertEqual(len(calls), 2)
        for cmd in calls:
            opts = cmd[cmd.index("-o") + 1]
            self.assertTrue("acl" in opts or "permissions" in opts, f"unsafe mount opts: {opts}")
            self.assertNotIn("force", opts)


if __name__ == "__main__":
    unittest.main()
