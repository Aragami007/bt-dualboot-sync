"""Tests for Issue #8: in-place Windows export, durable write intent, and conservative interruption recovery."""
import hashlib
import json
import os
import stat
import subprocess
import sys
import unittest
from unittest import mock

from tests.hive_builder import make_system_hive
from tests.support import ADAPTER, DEVICE, NEW, OLD, OTHER, TOOL_PATH, EngineTestCase, needs_reged, plain, read_bytes

ADAPTER_2 = "66:77:88:99:AA:BB"
DEVICE_2 = "11:22:33:44:55:66"
KEY_A_OLD = "00112233445566778899AABBCCDDEEFF"
KEY_A_NEW = "0011223344556677FFEEDDCCBBAA9988"  # shares first 8 bytes with KEY_A_OLD
KEY_B_OLD = "22" * 16
KEY_B_NEW = "33" * 16
SID_1 = f"{ADAPTER}/{DEVICE}"
SID_2 = f"{ADAPTER_2}/{DEVICE_2}"


def _multi_hive(self_sb, k1=KEY_A_OLD, k2=KEY_B_OLD, current=2, control_sets=2, clean=True, hiberboot=0):
    raw = make_system_hive(
        current=current,
        control_sets=control_sets,
        keys={
            plain(ADAPTER): {plain(DEVICE): bytes.fromhex(k1)},
            plain(ADAPTER_2): {plain(DEVICE_2): bytes.fromhex(k2)},
        },
        hiberboot=hiberboot,
        clean=clean,
    )
    with open(self_sb.hive, "wb") as f:
        f.write(raw)
    return raw


class CliImportFromAnyCwd(unittest.TestCase):
    def test_cli_imports_win_patch_regardless_of_cwd(self):
        env = dict(os.environ, PATH="/nonexistent")
        r = subprocess.run(
            [sys.executable, TOOL_PATH, "--help"],
            env=env,
            cwd="/tmp",
            capture_output=True,
            text=True,
        )
        self.assertEqual(0, r.returncode, msg=r.stderr)
        self.assertIn("--status", r.stdout)


@needs_reged
class InPlaceWindowsExportSlice1(EngineTestCase):

    def test_multi_target_export_patches_in_place_persists_intent_and_leaves_bluez_alone(self):
        orig_raw = _multi_hive(self.sb)
        hive_stat_before = os.stat(self.sb.hive)
        self.sb.ubuntu_record(KEY_A_NEW, device=DEVICE, adapter=ADAPTER)
        self.sb.ubuntu_record(KEY_B_NEW, device=DEVICE_2, adapter=ADAPTER_2)
        os.makedirs(self.sb.state_dir, mode=0o700, exist_ok=True)
        with open(os.path.join(self.sb.state_dir, "state.json"), "w") as f:
            json.dump({
                "version": 4,
                "installation_id": self.sb.installation_id,
                "boot_id": self.sb.boot_id,
                "session_snapshot": {},
                "devices": {
                    SID_1: {"baseline": KEY_A_OLD, "pending": None},
                    SID_2: {"baseline": KEY_B_OLD, "pending": None},
                },
                "write_intent": None,
                "last_outcome": None,
            }, f)

        observed_intent_during_patch = []
        orig_apply = self.tool.win_patch.apply_in_place_patch

        def spy_apply(hive_path, result):
            # Intent MUST already be persisted durably on disk before live hive bytes are touched
            on_disk = self.sb.state()["write_intent"]
            observed_intent_during_patch.append(on_disk)
            self.assertEqual(orig_raw, read_bytes(hive_path))
            return orig_apply(hive_path, result)

        orig_replace = os.replace

        def guard_hive_replace(src, dst):
            if os.path.abspath(dst) == os.path.abspath(self.sb.hive):
                raise AssertionError("os.replace must NEVER be called on the live Windows hive")
            return orig_replace(src, dst)

        with mock.patch.object(self.tool.win_patch, "apply_in_place_patch", side_effect=spy_apply), \
                mock.patch("os.replace", side_effect=guard_hive_replace):
            rc = self.sb.sync()

        self.assertEqual(0, rc)
        self.assertEqual([], self.sb.bluez_actions)
        self.assertEqual(1, len(observed_intent_during_patch))
        intent = observed_intent_during_patch[0]
        self.assertEqual("pending_write", intent["status"])
        self.assertEqual(self.sb.installation_id, intent["installation_id"])
        self.assertEqual("ControlSet002", intent["control_set"])
        self.assertEqual(len(orig_raw), intent["hive_identity"]["size"])
        self.assertEqual(hive_stat_before.st_ino, intent["hive_identity"]["ino"])
        self.assertEqual(hashlib.sha256(orig_raw).hexdigest(), intent["hive_identity"]["sha256"])
        self.assertTrue(intent["untouched_sha256"])
        self.assertTrue(os.path.isfile(intent["backup_path"]))
        self.assertEqual(0o600, stat.S_IMODE(os.stat(intent["backup_path"]).st_mode))
        self.assertEqual(orig_raw, read_bytes(intent["backup_path"]))
        self.assertEqual(2, len(intent["targets"]))
        for t in intent["targets"]:
            self.assertIn("vk_offset", t)
            self.assertIn("payload_offset", t)
            self.assertIn("old_bytes", t)
            self.assertIn("new_bytes", t)
            self.assertIn("source_ubuntu_key", t)

        # Inode, size, 4 KiB header, sequence numbers, and ControlSet001 preserved
        after_raw = read_bytes(self.sb.hive)
        hive_stat_after = os.stat(self.sb.hive)
        self.assertEqual(hive_stat_before.st_ino, hive_stat_after.st_ino)
        self.assertEqual(len(orig_raw), len(after_raw))
        self.assertEqual(orig_raw[:4096], after_raw[:4096])
        self.assertEqual(after_raw[4:8], after_raw[8:12])
        self.assertEqual(KEY_A_NEW, self.sb.windows_key(device=DEVICE, control_set="ControlSet002"))
        self.assertEqual(KEY_B_NEW, self.sb.windows_key(device=DEVICE_2, control_set="ControlSet002"))
        self.assertEqual(KEY_A_OLD, self.sb.windows_key(device=DEVICE, control_set="ControlSet001"))
        self.assertEqual(KEY_B_OLD, self.sb.windows_key(device=DEVICE_2, control_set="ControlSet001"))

        st = self.sb.state()
        self.assertIsNone(st["write_intent"])
        self.assertEqual(KEY_A_NEW, st["devices"][SID_1]["baseline"])
        self.assertEqual(KEY_B_NEW, st["devices"][SID_2]["baseline"])
        self.assertIsNone(st["devices"][SID_1]["pending"])
        self.assertIsNone(st["devices"][SID_2]["pending"])

    def test_pre_write_revalidation_aborts_if_ubuntu_source_changes_before_commit(self):
        orig_raw = _multi_hive(self.sb)
        self.sb.ubuntu_record(KEY_A_NEW, device=DEVICE, adapter=ADAPTER)
        self.sb.baseline(KEY_A_OLD)

        orig_rehearse = self.tool.win_patch.rehearse_patch

        def mutate_ubuntu_during_rehearsal(*args, **kwargs):
            res = orig_rehearse(*args, **kwargs)
            self.sb.ubuntu_record(OTHER, device=DEVICE, adapter=ADAPTER)
            return res

        with mock.patch.object(self.tool.win_patch, "rehearse_patch", side_effect=mutate_ubuntu_during_rehearsal):
            rc = self.sb.sync()

        self.assertEqual(0, rc)
        self.assertEqual(orig_raw, read_bytes(self.sb.hive))
        st = self.sb.state()
        self.assertIsNone(st["write_intent"])
        self.assertEqual("pending_push", st["devices"][SID_1]["outcome"])
        self.assertEqual([], self.sb.backups())

    def test_pre_write_revalidation_aborts_if_live_hive_changes_before_commit(self):
        orig_raw = _multi_hive(self.sb)
        self.sb.ubuntu_record(KEY_A_NEW, device=DEVICE, adapter=ADAPTER)
        self.sb.baseline(KEY_A_OLD)

        orig_rehearse = self.tool.win_patch.rehearse_patch
        mutated_holder = []

        def mutate_hive_during_rehearsal(*args, **kwargs):
            res = orig_rehearse(*args, **kwargs)
            mutated = _multi_hive(self.sb, k1=OTHER)
            mutated_holder.append(mutated)
            return res

        with mock.patch.object(self.tool.win_patch, "rehearse_patch", side_effect=mutate_hive_during_rehearsal):
            rc = self.sb.sync()

        self.assertEqual(0, rc)
        self.assertEqual(mutated_holder[0], read_bytes(self.sb.hive))
        st = self.sb.state()
        self.assertIsNone(st["write_intent"])
        self.assertEqual([], self.sb.backups())


def _setup_multi_target_baseline(sb):
    orig_raw = _multi_hive(sb)
    sb.ubuntu_record(KEY_A_NEW, device=DEVICE, adapter=ADAPTER)
    sb.ubuntu_record(KEY_B_NEW, device=DEVICE_2, adapter=ADAPTER_2)
    os.makedirs(sb.state_dir, mode=0o700, exist_ok=True)
    with open(os.path.join(sb.state_dir, "state.json"), "w") as f:
        json.dump({
            "version": 4,
            "installation_id": sb.installation_id,
            "boot_id": sb.boot_id,
            "session_snapshot": {},
            "devices": {
                SID_1: {"baseline": KEY_A_OLD, "pending": None},
                SID_2: {"baseline": KEY_B_OLD, "pending": None},
            },
            "write_intent": None,
            "last_outcome": None,
        }, f)
    return orig_raw


@needs_reged
class CommitBoundaryFaultInjectionTests(EngineTestCase):
    def test_fault_before_and_during_backup_leaves_hive_untouched_and_recovers(self):
        orig_raw = _setup_multi_target_baseline(self.sb)
        with mock.patch.object(self.tool, "_create_verified_hive_backup", side_effect=RuntimeError("crash-before-backup")):
            with self.assertRaises(RuntimeError):
                self.sb.sync()

        self.assertEqual(orig_raw, read_bytes(self.sb.hive))
        self.assertIsNone(self.sb.state()["write_intent"])
        self.assertEqual([], self.sb.backups())

        # Fault during atomic backup write (os.replace inside _write_private_bytes_atomic)
        orig_replace = os.replace

        def crash_on_bak_replace(src, dst):
            if "SYSTEM-" in os.path.basename(dst):
                raise RuntimeError("crash-during-backup")
            return orig_replace(src, dst)

        with mock.patch("os.replace", side_effect=crash_on_bak_replace):
            with self.assertRaises(RuntimeError):
                self.sb.sync()

        self.assertEqual(orig_raw, read_bytes(self.sb.hive))
        self.assertIsNone(self.sb.state()["write_intent"])
        self.assertEqual([], [b for b in self.sb.backups() if not b.startswith(".")])

        # Clean retry succeeds
        self.assertEqual(0, self.sb.sync())
        self.assertEqual(KEY_A_NEW, self.sb.windows_key(device=DEVICE, control_set="ControlSet002"))
        self.assertEqual(KEY_B_NEW, self.sb.windows_key(device=DEVICE_2, control_set="ControlSet002"))
        self.assertIsNone(self.sb.state()["write_intent"])

    def test_fault_after_backup_before_intent_leaves_hive_untouched_and_recovers(self):
        orig_raw = _setup_multi_target_baseline(self.sb)
        with mock.patch.object(self.tool, "save_state", side_effect=RuntimeError("crash-before-intent")):
            with self.assertRaises(RuntimeError):
                self.sb.sync()

        self.assertEqual(orig_raw, read_bytes(self.sb.hive))
        self.assertIsNone(self.sb.state()["write_intent"])
        bks = [b for b in self.sb.backups() if b.startswith("SYSTEM-")]
        self.assertEqual(1, len(bks))
        self.assertEqual(orig_raw, read_bytes(os.path.join(self.sb.state_dir, "backups", bks[0])))

        self.assertEqual(0, self.sb.sync())
        self.assertEqual(KEY_A_NEW, self.sb.windows_key(device=DEVICE, control_set="ControlSet002"))
        self.assertEqual(KEY_B_NEW, self.sb.windows_key(device=DEVICE_2, control_set="ControlSet002"))
        self.assertIsNone(self.sb.state()["write_intent"])

    def test_fault_after_intent_before_patch_protects_backup_and_replans_without_blind_replay(self):
        for changed_ubuntu in (False, True):
            with self.subTest(changed_ubuntu=changed_ubuntu):
                self.setUp()
                orig_raw = _setup_multi_target_baseline(self.sb)
                with mock.patch.object(
                    self.tool.win_patch, "apply_in_place_patch", side_effect=RuntimeError("crash-before-patch")
                ):
                    with self.assertRaises(RuntimeError):
                        self.sb.sync()

                self.assertEqual(orig_raw, read_bytes(self.sb.hive))
                st = self.sb.state()
                self.assertEqual("pending_write", st["write_intent"]["status"])
                bk_path = st["write_intent"]["backup_path"]
                self.assertTrue(os.path.isfile(bk_path))

                # Pruning >5 hive backups must NEVER delete the backup referenced by incomplete write_intent
                bk_dir = os.path.join(self.sb.state_dir, "backups")
                for i in range(6):
                    extra = os.path.join(bk_dir, f"SYSTEM-2099010{i}-000000")
                    with open(extra, "wb") as f:
                        f.write(b"old-bk")
                    os.chmod(extra, 0o600)
                self.tool._prune_hive_backups(bk_dir, self.tool._collect_protected_backups(st))
                self.assertTrue(os.path.isfile(bk_path))

                expected_a = KEY_A_NEW
                if changed_ubuntu:
                    # User re-paired device 1 to OTHER before recovery -> all-old re-plans instead of blind replay
                    expected_a = OTHER
                    self.sb.ubuntu_record(OTHER, device=DEVICE, adapter=ADAPTER)

                self.assertEqual(0, self.sb.sync())
                self.assertEqual(expected_a, self.sb.windows_key(device=DEVICE, control_set="ControlSet002"))
                self.assertEqual(KEY_B_NEW, self.sb.windows_key(device=DEVICE_2, control_set="ControlSet002"))
                st_after = self.sb.state()
                self.assertIsNone(st_after["write_intent"])
                self.assertEqual(expected_a, st_after["devices"][SID_1]["baseline"])
                self.assertEqual(KEY_B_NEW, st_after["devices"][SID_2]["baseline"])

    def test_fault_mid_patch_torn_multi_target_repairs_remaining_bytes_in_place(self):
        for case in ("target1_done_target2_half", "target1_half_target2_old"):
            with self.subTest(case=case):
                self.setUp()
                orig_raw = _setup_multi_target_baseline(self.sb)
                hive_stat_before = os.stat(self.sb.hive)

                def torn_patch(hive_path, result):
                    with open(hive_path, "r+b") as f:
                        if case == "target1_done_target2_half":
                            d1, d2 = result.descriptors
                            f.seek(d1.payload_offset)
                            f.write(d1.new_bytes)
                            f.seek(d2.payload_offset)
                            f.write(d2.new_bytes[:8])
                        else:
                            d1, _d2 = result.descriptors
                            f.seek(d1.payload_offset + 8)
                            f.write(d1.new_bytes[8:12])
                        f.flush()
                    raise RuntimeError("power-loss-mid-patch")

                with mock.patch.object(self.tool.win_patch, "apply_in_place_patch", side_effect=torn_patch):
                    with self.assertRaises(RuntimeError):
                        self.sb.sync()

                st = self.sb.state()
                self.assertEqual("pending_write", st["write_intent"]["status"])
                untouched_fp = st["write_intent"]["untouched_sha256"]

                # Next run recovers conservatively in place
                rc = self.sb.sync()
                self.assertEqual(0, rc)
                self.assertEqual(hive_stat_before.st_ino, os.stat(self.sb.hive).st_ino)
                after_raw = read_bytes(self.sb.hive)
                self.assertEqual(len(orig_raw), len(after_raw))
                self.assertEqual(orig_raw[:4096], after_raw[:4096])
                descs, fp_after = self.tool.win_patch.map_hive_targets(
                    after_raw, [(ADAPTER, DEVICE, KEY_A_NEW), (ADAPTER_2, DEVICE_2, KEY_B_NEW)]
                )
                self.assertEqual(untouched_fp, fp_after)
                self.assertEqual(KEY_A_NEW, self.sb.windows_key(device=DEVICE, control_set="ControlSet002"))
                self.assertEqual(KEY_B_NEW, self.sb.windows_key(device=DEVICE_2, control_set="ControlSet002"))
                st_after = self.sb.state()
                self.assertIsNone(st_after["write_intent"])
                self.assertEqual(KEY_A_NEW, st_after["devices"][SID_1]["baseline"])
                self.assertEqual(KEY_B_NEW, st_after["devices"][SID_2]["baseline"])
                self.assertIsNone(st_after["devices"][SID_1]["pending"])
                self.assertIsNone(st_after["devices"][SID_2]["pending"])

    def test_fault_after_patch_before_readback_and_before_state_commit(self):
        for crash_stage in ("before_written_unverified_save", "before_readback", "before_final_commit"):
            with self.subTest(crash_stage=crash_stage):
                self.setUp()
                _setup_multi_target_baseline(self.sb)
                orig_save = self.tool.save_state
                save_calls = [0]

                def flaky_save(env, st):
                    save_calls[0] += 1
                    if crash_stage == "before_written_unverified_save" and save_calls[0] == 2:
                        raise RuntimeError("crash-after-patch-before-unverified-save")
                    if crash_stage == "before_final_commit" and save_calls[0] == 3:
                        raise RuntimeError("crash-after-readback-before-commit")
                    return orig_save(env, st)

                if crash_stage == "before_readback":
                    with mock.patch.object(
                        self.tool, "_verify_live_hive_readback", side_effect=RuntimeError("crash-before-readback")
                    ):
                        with self.assertRaises(RuntimeError):
                            self.sb.sync()
                    self.assertEqual("written_unverified", self.sb.state()["write_intent"]["status"])
                else:
                    with mock.patch.object(self.tool, "save_state", side_effect=flaky_save):
                        with self.assertRaises(RuntimeError):
                            self.sb.sync()
                    expected_status = "pending_write" if crash_stage == "before_written_unverified_save" else "written_unverified"
                    self.assertEqual(expected_status, self.sb.state()["write_intent"]["status"])

                # Next run verifies all-new payloads via reged without re-patching and commits baseline/intent
                with mock.patch.object(
                    self.tool.win_patch, "apply_in_place_patch", side_effect=AssertionError("must not re-patch all-new")
                ):
                    rc = self.sb.sync()

                self.assertEqual(0, rc)
                self.assertEqual(KEY_A_NEW, self.sb.windows_key(device=DEVICE, control_set="ControlSet002"))
                self.assertEqual(KEY_B_NEW, self.sb.windows_key(device=DEVICE_2, control_set="ControlSet002"))
                st_after = self.sb.state()
                self.assertIsNone(st_after["write_intent"])
                self.assertEqual(KEY_A_NEW, st_after["devices"][SID_1]["baseline"])
                self.assertEqual(KEY_B_NEW, st_after["devices"][SID_2]["baseline"])
                self.assertIsNone(st_after["devices"][SID_1]["pending"])
                self.assertIsNone(st_after["devices"][SID_2]["pending"])


def _trigger_torn_mid_patch(sb, tool):
    """Run sync and crash mid-patch leaving a torn byte mixture + pending_write intent."""
    orig_raw = _setup_multi_target_baseline(sb)

    def torn_patch(hive_path, result):
        d1, _d2 = result.descriptors
        with open(hive_path, "r+b") as f:
            f.seek(d1.payload_offset + 8)
            f.write(d1.new_bytes[8:12])
            f.flush()
        raise RuntimeError("power-loss-mid-patch")

    with mock.patch.object(tool.win_patch, "apply_in_place_patch", side_effect=torn_patch):
        try:
            sb.sync()
        except RuntimeError:
            pass
    return orig_raw


@needs_reged
class ConservativeRecoveryRefusalTests(EngineTestCase):
    def _assert_refused_without_write_or_backup_restore(self, expected_hive_bytes):
        st_before = self.sb.state()
        bk_path = st_before["write_intent"]["backup_path"]
        bk_bytes = read_bytes(bk_path)
        rc = self.sb.sync()
        self.assertEqual(self.tool.EXIT_NEEDS_ATTENTION, rc)
        self.assertEqual(expected_hive_bytes, read_bytes(self.sb.hive))
        # Backup must never be automatically restored onto the live hive
        self.assertNotEqual(bk_bytes, read_bytes(self.sb.hive))
        self.assertTrue(os.path.isfile(bk_path))
        st_after = self.sb.state()
        self.assertIsNotNone(st_after["write_intent"])
        self.assertEqual("blocked_intent", st_after["devices"][SID_1]["outcome"])
        self.assertEqual("blocked_intent", st_after["devices"][SID_2]["outcome"])

    def test_mixed_bytes_refused_when_ubuntu_source_changed_or_removed(self):
        for mutation in ("re_paired", "removed"):
            with self.subTest(mutation=mutation):
                self.setUp()
                _trigger_torn_mid_patch(self.sb, self.tool)
                torn_bytes = read_bytes(self.sb.hive)

                if mutation == "re_paired":
                    self.sb.ubuntu_record(OTHER, device=DEVICE, adapter=ADAPTER)
                else:
                    os.unlink(os.path.join(self.sb.bt_dir, ADAPTER, DEVICE, "info"))

                self._assert_refused_without_write_or_backup_restore(torn_bytes)

    def test_refuses_unknown_payload_bytes_and_third_key(self):
        for case in ("single_unknown_byte", "third_key"):
            with self.subTest(case=case):
                self.setUp()
                _trigger_torn_mid_patch(self.sb, self.tool)
                st = self.sb.state()
                off = st["write_intent"]["targets"][0]["payload_offset"]
                buf = bytearray(read_bytes(self.sb.hive))
                if case == "single_unknown_byte":
                    buf[off + 15] = 0x5A  # neither KEY_A_OLD[15] (0xFF) nor KEY_A_NEW[15] (0x88)
                else:
                    buf[off : off + 16] = bytes.fromhex(OTHER)
                with open(self.sb.hive, "wb") as f:
                    f.write(buf)
                mutated = bytes(buf)

                self._assert_refused_without_write_or_backup_restore(mutated)

    def test_refuses_altered_untouched_content(self):
        _trigger_torn_mid_patch(self.sb, self.tool)
        st = self.sb.state()
        targets = st["write_intent"]["targets"]
        protected_ranges = [(t["payload_offset"], t["payload_offset"] + 16) for t in targets]
        buf = bytearray(read_bytes(self.sb.hive))
        # Find a trailing hbin padding byte outside all payload ranges
        flip_off = len(buf) - 1
        while any(s <= flip_off < e for s, e in protected_ranges):
            flip_off -= 1
        buf[flip_off] ^= 0x01
        with open(self.sb.hive, "wb") as f:
            f.write(buf)
        mutated = bytes(buf)

        self._assert_refused_without_write_or_backup_restore(mutated)

    def test_refuses_intervening_windows_boot_controlset_switch_and_dirty_hive(self):
        # Case A: ControlSet switched (Select\Current = 1 instead of 2)
        _trigger_torn_mid_patch(self.sb, self.tool)
        rebuilt_cs1 = _multi_hive(self.sb, k1=KEY_A_NEW, k2=KEY_B_NEW, current=1, control_sets=2)
        self._assert_refused_without_write_or_backup_restore(rebuilt_cs1)

        # Case B: Hive header sequence numbers dirty (Windows crashed / unclean)
        self.setUp()
        _trigger_torn_mid_patch(self.sb, self.tool)
        buf = bytearray(read_bytes(self.sb.hive))
        buf[8] ^= 0x01  # seq2 != seq1
        with open(self.sb.hive, "wb") as f:
            f.write(buf)
        self._assert_refused_without_write_or_backup_restore(bytes(buf))

    def test_refuses_layout_change_and_file_replacement(self):
        # Case A: File replaced via os.replace (inode changed, even with matching keys/size)
        orig_raw = _trigger_torn_mid_patch(self.sb, self.tool)
        torn_bytes = read_bytes(self.sb.hive)
        tmp_new = self.sb.hive + ".replaced"
        with open(tmp_new, "wb") as f:
            f.write(torn_bytes)
        os.replace(tmp_new, self.sb.hive)
        self._assert_refused_without_write_or_backup_restore(torn_bytes)

        # Case B: Hive layout/size changed (extra key added in Windows -> cells/offsets/size shifted)
        self.setUp()
        _trigger_torn_mid_patch(self.sb, self.tool)
        expanded = make_system_hive(
            current=2,
            control_sets=2,
            keys={
                plain(ADAPTER): {
                    plain(DEVICE): bytes.fromhex(KEY_A_OLD),
                    "AABBCCDDEE00": bytes.fromhex(OTHER),
                },
                plain(ADAPTER_2): {plain(DEVICE_2): bytes.fromhex(KEY_B_OLD)},
            },
        )
        with open(self.sb.hive, "wb") as f:
            f.write(expanded)
        self._assert_refused_without_write_or_backup_restore(expanded)

    def test_refuses_invalid_offsets_and_missing_intent_fields(self):
        for tamper in ("vk_offset", "payload_offset", "missing_untouched_sha256", "wrong_installation_id"):
            with self.subTest(tamper=tamper):
                self.setUp()
                _trigger_torn_mid_patch(self.sb, self.tool)
                torn_bytes = read_bytes(self.sb.hive)
                st = self.sb.state()
                if tamper == "vk_offset":
                    st["write_intent"]["targets"][0]["vk_offset"] += 8
                elif tamper == "payload_offset":
                    st["write_intent"]["targets"][0]["payload_offset"] += 8
                elif tamper == "missing_untouched_sha256":
                    st["write_intent"].pop("untouched_sha256", None)
                elif tamper == "wrong_installation_id":
                    st["write_intent"]["installation_id"] = "other-win-vol"
                with open(os.path.join(self.sb.state_dir, "state.json"), "w") as f:
                    json.dump(st, f)

                self._assert_refused_without_write_or_backup_restore(torn_bytes)

    def test_refuses_unsafe_mount_and_ticket5_safety_failures_during_recovery(self):
        safety_cases = [
            "hiberfil",
            "fast_startup",
            "dirty_volume",
            "pre_existing_unverified",
            "force_mount_opt",
            "read_only",
            "pull_only",
        ]
        for case in safety_cases:
            with self.subTest(case=case):
                self.setUp()
                _trigger_torn_mid_patch(self.sb, self.tool)
                if case == "hiberfil":
                    with open(os.path.join(self.sb.win_root, "hiberfil.sys"), "wb") as f:
                        f.write(b"HIBR")
                elif case == "fast_startup":
                    # Flip HiberbootEnabled=0 -> 1? Better: all-old intent with fast_startup hive!
                    #Wait: if we flip HiberbootEnabled inside torn hive, untouched_sha256 also changes.
                    # Test safety gate before untouched check by keeping original torn hive and testing dirty/mount/hiberfil,
                    # AND test fast_startup on an all-old intent with hiberboot=1!
                    pass

                if case == "fast_startup":
                    self.setUp()
                    _multi_hive(self.sb, hiberboot=1)
                    # Simulate crash after intent with hiberboot=0, or test pre-existing state with hiberboot=1 hive:
                    raw_fs = _multi_hive(self.sb, hiberboot=1)
                    descs, fp = self.tool.win_patch.map_hive_targets(
                        raw_fs, [(ADAPTER, DEVICE, KEY_A_NEW), (ADAPTER_2, DEVICE_2, KEY_B_NEW)]
                    )
                    self.sb.ubuntu_record(KEY_A_NEW, device=DEVICE, adapter=ADAPTER)
                    self.sb.ubuntu_record(KEY_B_NEW, device=DEVICE_2, adapter=ADAPTER_2)
                    bk = os.path.join(self.sb.state_dir, "backups", "SYSTEM-test")
                    os.makedirs(os.path.dirname(bk), mode=0o700, exist_ok=True)
                    with open(bk, "wb") as f:
                        f.write(raw_fs)
                    os.chmod(bk, 0o600)
                    # Simulate a torn mid-patch write on disk before Fast Startup check fails
                    torn_buf = bytearray(raw_fs)
                    torn_buf[descs[0].payload_offset + 8 : descs[0].payload_offset + 12] = bytes.fromhex(KEY_A_NEW)[8:12]
                    with open(self.sb.hive, "wb") as f:
                        f.write(torn_buf)
                    with open(os.path.join(self.sb.state_dir, "state.json"), "w") as f:
                        json.dump({
                            "version": 4,
                            "installation_id": self.sb.installation_id,
                            "boot_id": self.sb.boot_id,
                            "session_snapshot": {},
                            "devices": {
                                SID_1: {"baseline": KEY_A_OLD, "pending": None},
                                SID_2: {"baseline": KEY_B_OLD, "pending": None},
                            },
                            "write_intent": {
                                "status": "pending_write",
                                "installation_id": self.sb.installation_id,
                                "control_set": "ControlSet002",
                                "hive_identity": {
                                    "size": len(raw_fs),
                                    "sha256": hashlib.sha256(raw_fs).hexdigest(),
                                    "ino": os.stat(self.sb.hive).st_ino,
                                },
                                "backup_path": bk,
                                "untouched_sha256": fp,
                                "devices": [SID_1, SID_2],
                                "targets": [
                                    {
                                        "sid": SID_1,
                                        "adapter": descs[0].adapter,
                                        "device": descs[0].device,
                                        "vk_offset": descs[0].vk_offset,
                                        "payload_offset": descs[0].payload_offset,
                                        "old_bytes": KEY_A_OLD,
                                        "new_bytes": KEY_A_NEW,
                                        "source_ubuntu_key": KEY_A_NEW,
                                    },
                                    {
                                        "sid": SID_2,
                                        "adapter": descs[1].adapter,
                                        "device": descs[1].device,
                                        "vk_offset": descs[1].vk_offset,
                                        "payload_offset": descs[1].payload_offset,
                                        "old_bytes": KEY_B_OLD,
                                        "new_bytes": KEY_B_NEW,
                                        "source_ubuntu_key": KEY_B_NEW,
                                    },
                                ],
                            },
                            "last_outcome": None,
                        }, f)
                elif case == "dirty_volume":
                    self.sb.dirty_state = "dirty"
                elif case == "pre_existing_unverified":
                    self.sb.pre_existing_mount = True
                    self.sb.mount_options = ["rw", "relatime"]
                    self.sb.mount_evidence_verified = False
                elif case == "force_mount_opt":
                    self.sb.mount_options = ["rw", "force"]
                elif case == "read_only":
                    self.sb.volume_writable = False

                expected_bytes = read_bytes(self.sb.hive)
                if case == "pull_only":
                    rc = self.sb.sync("--pull-only")
                    self.assertEqual(self.tool.EXIT_NEEDS_ATTENTION, rc)
                    self.assertEqual(expected_bytes, read_bytes(self.sb.hive))
                    self.assertIsNotNone(self.sb.state()["write_intent"])
                else:
                    self._assert_refused_without_write_or_backup_restore(expected_bytes)

    def test_status_and_dry_run_with_incomplete_intent_change_nothing(self):
        _trigger_torn_mid_patch(self.sb, self.tool)
        before = self.sb.snapshot()

        self.sb.log.clear()
        rc_status = self.sb.sync("--status")
        self.assertEqual(0, rc_status)
        self.assertNothingChanged(before)
        joined = "\n".join(self.sb.log)
        self.assertIn("blocked_intent", joined)
        self.assertIn("exit category: needs_attention", joined)
        for secret in (KEY_A_OLD, KEY_A_NEW, KEY_B_OLD, KEY_B_NEW):
            self.assertNotIn(secret, joined)

        rc_dry = self.sb.sync("--dry-run")
        self.assertEqual(0, rc_dry)
        self.assertNothingChanged(before)
