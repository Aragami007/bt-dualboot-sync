"""Tests for Issue #6: exclusive locking, BlueZ coordination, safe Ubuntu record repair, and atomic writes."""
import errno
import fcntl
import json
import os
import stat
import subprocess
import threading
import time
from unittest import mock

from tests.support import ADAPTER, DEVICE, NEW, OLD, OTHER, EngineTestCase, needs_reged, read_bytes

SID = f"{ADAPTER}/{DEVICE}"


@needs_reged
class ExclusiveLocking(EngineTestCase):
    def test_contended_lock_returns_exit_busy_without_mutating_stores(self):
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD)
        os.makedirs(self.sb.state_dir, mode=0o700, exist_ok=True)
        lock_path = os.path.join(self.sb.state_dir, "sync.lock")
        with open(lock_path, "w") as lock_f:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                before_info = self.sb.ubuntu_info()
                before_state = self.sb.state()
                env = self.sb.env()
                env.lock = lambda sd: self.tool.exclusive_sync_lock(sd, timeout=0.05, poll_interval=0.01)
                rc = self.tool.run_sync(self.tool.parse_args([]), env)
            finally:
                fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)

        self.assertEqual(self.tool.EXIT_BUSY, rc)
        self.assertEqual(2, rc)
        self.assertTrue(any("exit category: busy" in line for line in self.sb.log))
        self.assertEqual(before_info, self.sb.ubuntu_info())
        self.assertEqual(before_state, self.sb.state())
        self.assertEqual([], self.sb.bluez_actions)

    def test_bounded_wait_succeeds_when_lock_is_released_before_timeout(self):
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD)
        os.makedirs(self.sb.state_dir, mode=0o700, exist_ok=True)
        lock_path = os.path.join(self.sb.state_dir, "sync.lock")
        lock_f = open(lock_path, "w")
        fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

        def release_soon():
            time.sleep(0.05)
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)
            lock_f.close()

        t = threading.Thread(target=release_soon, daemon=True)
        t.start()
        env = self.sb.env()
        env.lock = lambda sd: self.tool.exclusive_sync_lock(sd, timeout=1.0, poll_interval=0.01)
        rc = self.tool.run_sync(self.tool.parse_args([]), env)
        t.join(timeout=2.0)

        self.assertEqual(0, rc)
        self.assertEqual(NEW, self.sb.ubuntu_key())

    def test_status_and_dry_run_do_not_block_on_contended_lock_or_mutate_state_dir(self):
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD)
        os.makedirs(self.sb.state_dir, mode=0o700, exist_ok=True)
        lock_path = os.path.join(self.sb.state_dir, "sync.lock")
        with open(lock_path, "w") as lock_f:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                before = self.sb.snapshot()
                for flag in ("--status", "--dry-run"):
                    with self.subTest(flag=flag):
                        rc = self.sb.sync(flag)
                        self.assertEqual(0, rc)
                        self.assertNothingChanged(before)
            finally:
                fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)

    def test_mutable_run_enforces_0700_on_existing_state_dir_and_0600_on_lock_file(self):
        os.makedirs(self.sb.state_dir, mode=0o755, exist_ok=True)
        os.chmod(self.sb.state_dir, 0o755)
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(OLD)

        rc = self.sb.sync()

        self.assertEqual(0, rc)
        self.assertEqual(0o700, stat.S_IMODE(os.stat(self.sb.state_dir).st_mode))
        lock_path = os.path.join(self.sb.state_dir, "sync.lock")
        self.assertTrue(os.path.isfile(lock_path))
        self.assertEqual(0o600, stat.S_IMODE(os.stat(lock_path).st_mode))


@needs_reged
class UbuntuRecordValidationAndRepair(EngineTestCase):
    def _write_raw_info(self, content, device=DEVICE, adapter=ADAPTER):
        d = os.path.join(self.sb.bt_dir, adapter, device)
        os.makedirs(d, mode=0o700, exist_ok=True)
        p = os.path.join(d, "info")
        with open(p, "w", encoding="utf-8") as f:
            f.write(content)
        return p

    def test_repair_updates_only_linkkey_key_and_preserves_metadata_and_unrelated_sections(self):
        original = (
            "# preserve comment\n"
            "[General]\n"
            "Name=Studio Headphones\n"
            "Class=0x240404\n"
            "Trusted=true\n"
            "Blocked=false\n"
            "\n"
            "[LinkKey]\n"
            f"Key={OLD}\n"
            "Type=5\n"
            "PINLength=8\n"
            "\n"
            "[DeviceID]\n"
            "Source=2\n"
            "Vendor=0x1234\n"
            "\n"
            "[LongTermKey]\n"
            f"Key={'AB' * 16}\n"
            "EncSize=16\n"
        )
        p = self._write_raw_info(original)
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.baseline(OLD)

        rc = self.sb.sync()

        self.assertEqual(0, rc)
        expected = original.replace(f"Key={OLD}", f"Key={NEW}", 1)
        self.assertEqual(expected, self.sb.ubuntu_info())
        self.assertEqual(NEW, self.sb.state()["devices"][SID]["baseline"])
        self.assertTrue(os.path.isfile(p))

    def test_missing_required_linkkey_metadata_or_malformed_key_is_refused_without_inventing_fields(self):
        cases = [
            ("missing_type", f"[General]\nName=X\n\n[LinkKey]\nKey={OLD}\nPINLength=0\n"),
            ("missing_pin_length", f"[General]\nName=X\n\n[LinkKey]\nKey={OLD}\nType=4\n"),
            ("missing_key", "[General]\nName=X\n\n[LinkKey]\nType=4\nPINLength=0\n"),
            ("invalid_type", f"[General]\nName=X\n\n[LinkKey]\nKey={OLD}\nType=bogus\nPINLength=0\n"),
            ("malformed_key", "[General]\nName=X\n\n[LinkKey]\nKey=1234ZZZZ\nType=4\nPINLength=0\n"),
        ]
        for label, body in cases:
            with self.subTest(case=label):
                self.setUp()
                self._write_raw_info(body)
                self.sb.windows_hive({DEVICE: NEW})
                self.sb.baseline(OLD)

                rc = self.sb.sync()

                self.assertEqual(self.tool.EXIT_NEEDS_ATTENTION, rc)
                self.assertEqual(body, self.sb.ubuntu_info())
                self.assertEqual("needs_attention", self.sb.state()["devices"][SID]["outcome"])
                self.assertEqual(OLD, self.sb.state()["devices"][SID]["baseline"])
                self.assertEqual([], self.sb.backups())

    def test_write_linux_key_refuses_existing_record_without_linkkey_section_or_invalid_key(self):
        no_linkkey = "[General]\nName=BLE Only\nTrusted=true\n"
        self._write_raw_info(no_linkkey)
        self.assertFalse(self.tool.write_linux_key(self.sb.env(), ADAPTER, DEVICE, NEW, create=False))
        self.assertEqual(no_linkkey, self.sb.ubuntu_info())
        # Malformed target key is also refused
        self.sb.ubuntu_record(OLD)
        self.assertFalse(self.tool.write_linux_key(self.sb.env(), ADAPTER, DEVICE, "BADKEY", create=False))
        self.assertEqual(OLD, self.sb.ubuntu_key())

    def test_create_flag_is_opt_in_and_discloses_assumed_metadata(self):
        self.sb.windows_hive({DEVICE: NEW})
        os.makedirs(os.path.join(self.sb.bt_dir, ADAPTER), mode=0o700, exist_ok=True)

        # Default run without --create leaves Windows-only device absent
        rc0 = self.sb.sync()
        self.assertEqual(0, rc0)
        self.assertIsNone(self.sb.ubuntu_key())

        # With --create, creates record and discloses assumed Type=4, PINLength=0 without leaking key
        self.sb.log.clear()
        rc1 = self.sb.sync("--create")
        self.assertEqual(0, rc1)
        self.assertEqual(NEW, self.sb.ubuntu_key())
        info = self.sb.ubuntu_info()
        self.assertIn("Type=4", info)
        self.assertIn("PINLength=0", info)
        joined = "\n".join(self.sb.log)
        self.assertIn("Type=4", joined)
        self.assertIn("PINLength=0", joined)
        self.assertIn("experimental", joined.lower())
        self.assertNotIn(NEW, joined)


@needs_reged
class PrivateAtomicBackupsAndSymlinkSafety(EngineTestCase):
    def test_symlinks_are_rejected_across_ubuntu_and_state_paths(self):
        for case in ("info_symlink", "device_symlink", "adapter_symlink", "bt_dir_symlink",
                     "backup_dir_symlink", "state_file_symlink", "lock_file_symlink"):
            with self.subTest(case=case):
                self.setUp()
                victim = os.path.join(self.sb.tmp, "victim")
                with open(victim, "w") as f:
                    f.write("UNTOUCHED")
                victim_dir = os.path.join(self.sb.tmp, "victim_dir")
                os.makedirs(victim_dir, mode=0o700)
                with open(os.path.join(victim_dir, "info"), "w") as f:
                    f.write(f"[General]\nName=V\n\n[LinkKey]\nKey={OLD}\nType=4\nPINLength=0\n")

                self.sb.windows_hive({DEVICE: NEW})
                if case == "info_symlink":
                    dev_dir = os.path.join(self.sb.bt_dir, ADAPTER, DEVICE)
                    os.makedirs(dev_dir, mode=0o700, exist_ok=True)
                    os.symlink(victim, os.path.join(dev_dir, "info"))
                    self.sb.baseline(OLD)
                    rc = self.sb.sync()
                    self.assertNotEqual(0, rc)
                    with open(victim) as f:
                        self.assertEqual("UNTOUCHED", f.read())
                elif case == "device_symlink":
                    ad_dir = os.path.join(self.sb.bt_dir, ADAPTER)
                    os.makedirs(ad_dir, mode=0o700, exist_ok=True)
                    os.symlink(victim_dir, os.path.join(ad_dir, DEVICE))
                    self.sb.baseline(OLD)
                    rc = self.sb.sync()
                    self.assertNotEqual(0, rc)
                    with open(os.path.join(victim_dir, "info")) as f:
                        self.assertIn(OLD, f.read())
                elif case == "adapter_symlink":
                    os.makedirs(self.sb.bt_dir, mode=0o700, exist_ok=True)
                    os.symlink(victim_dir, os.path.join(self.sb.bt_dir, ADAPTER))
                    self.sb.baseline(OLD)
                    rc = self.sb.sync()
                    self.assertEqual(self.tool.EXIT_ERROR, rc)
                elif case == "bt_dir_symlink":
                    os.symlink(victim_dir, self.sb.bt_dir)
                    self.sb.baseline(OLD)
                    rc = self.sb.sync()
                    self.assertEqual(self.tool.EXIT_ERROR, rc)
                elif case == "backup_dir_symlink":
                    self.sb.ubuntu_record(OLD)
                    self.sb.baseline(OLD)
                    os.symlink(victim_dir, os.path.join(self.sb.state_dir, "backups"))
                    rc = self.sb.sync()
                    self.assertEqual(OLD, self.sb.ubuntu_key())
                    self.assertEqual(OLD, self.sb.state()["devices"][SID]["baseline"])
                    self.assertEqual("pull", self.sb.state()["devices"][SID]["pending"]["direction"])
                    self.assertEqual(["info"], os.listdir(victim_dir))
                elif case == "state_file_symlink":
                    self.sb.ubuntu_record(OLD)
                    os.makedirs(self.sb.state_dir, mode=0o700, exist_ok=True)
                    os.symlink(victim, os.path.join(self.sb.state_dir, "state.json"))
                    rc = self.sb.sync()
                    self.assertEqual(self.tool.EXIT_ERROR, rc)
                    with open(victim) as f:
                        self.assertEqual("UNTOUCHED", f.read())
                elif case == "lock_file_symlink":
                    self.sb.ubuntu_record(OLD)
                    os.makedirs(self.sb.state_dir, mode=0o700, exist_ok=True)
                    os.symlink(victim, os.path.join(self.sb.state_dir, "sync.lock"))
                    rc = self.sb.sync()
                    self.assertEqual(self.tool.EXIT_ERROR, rc)
                    with open(victim) as f:
                        self.assertEqual("UNTOUCHED", f.read())

    def test_existing_broad_permissions_are_tightened_to_0700_and_0600(self):
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD)

        ad_dir = os.path.join(self.sb.bt_dir, ADAPTER)
        dev_dir = os.path.join(ad_dir, DEVICE)
        info_path = os.path.join(dev_dir, "info")
        bk_root = os.path.join(self.sb.state_dir, "backups")
        old_bk_dir = os.path.join(bk_root, "linux-20230101-000000", ADAPTER, DEVICE)
        os.makedirs(old_bk_dir, exist_ok=True)
        old_bk_file = os.path.join(old_bk_dir, "info")
        with open(old_bk_file, "w") as f:
            f.write("old backup")

        for d in (self.sb.bt_dir, ad_dir, dev_dir, self.sb.state_dir, bk_root,
                  os.path.join(bk_root, "linux-20230101-000000"),
                  os.path.join(bk_root, "linux-20230101-000000", ADAPTER),
                  old_bk_dir):
            os.chmod(d, 0o755)
        for fp in (info_path, os.path.join(self.sb.state_dir, "state.json"), old_bk_file):
            os.chmod(fp, 0o644)

        rc = self.sb.sync()

        self.assertEqual(0, rc)
        for d in (self.sb.bt_dir, ad_dir, dev_dir, self.sb.state_dir, bk_root, old_bk_dir):
            self.assertEqual(0o700, stat.S_IMODE(os.stat(d).st_mode), f"dir {d} not 0700")
        for fp in (info_path, os.path.join(self.sb.state_dir, "state.json"), old_bk_file):
            self.assertEqual(0o600, stat.S_IMODE(os.stat(fp).st_mode), f"file {fp} not 0600")
        # New backup also private and matches previous OLD info
        new_bks = [b for b in self.sb.backups() if b.startswith("linux-") and b != "linux-20230101-000000"]
        self.assertEqual(1, len(new_bks))
        new_bk_file = os.path.join(bk_root, new_bks[0], ADAPTER, DEVICE, "info")
        self.assertEqual(0o600, stat.S_IMODE(os.stat(new_bk_file).st_mode))
        self.assertIn(OLD, open(new_bk_file).read())

    def test_exclusive_temp_ignores_preplanted_btsync_new_and_verifies_readback_before_baseline(self):
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD)
        dev_dir = os.path.join(self.sb.bt_dir, ADAPTER, DEVICE)
        decoy = os.path.join(self.sb.tmp, "decoy")
        with open(decoy, "w") as f:
            f.write("DECOY")
        os.symlink(decoy, os.path.join(dev_dir, "info.btsync-new"))

        rc = self.sb.sync()

        self.assertEqual(0, rc)
        self.assertEqual(NEW, self.sb.ubuntu_key())
        with open(decoy) as f:
            self.assertEqual("DECOY", f.read())

        # Now simulate read-back verification failure: baseline must NOT advance
        self.sb.windows_hive({DEVICE: OTHER})
        self.sb.baseline(NEW)
        orig_replace = os.replace

        def tamper_replace(src, dst):
            orig_replace(src, dst)
            if dst.endswith(os.sep + "info") and self.sb.bt_dir in dst:
                # Corrupt destination right after replace so read-back verification detects mismatch
                with open(dst, "w") as f:
                    f.write("[General]\nName=Noise 3\n\n[LinkKey]\nKey=DEADBEEF\nType=4\nPINLength=0\n")
                os.chmod(dst, 0o600)

        with mock.patch("os.replace", side_effect=tamper_replace):
            rc2 = self.sb.sync()

        self.assertEqual(0, rc2)
        st = self.sb.state()
        self.assertEqual(NEW, st["devices"][SID]["baseline"])
        self.assertEqual("pull", st["devices"][SID]["pending"]["direction"])

    def test_backup_retention_preserves_backups_referenced_by_intents_and_avoids_same_second_clobber(self):
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD)
        bk_root = os.path.join(self.sb.state_dir, "backups")
        os.makedirs(bk_root, mode=0o700, exist_ok=True)

        # Create 7 historical linux backups and 7 historical SYSTEM backups
        linux_dirs = []
        hive_bks = []
        for i in range(7):
            ldir = os.path.join(bk_root, f"linux-2023010{i}-000000")
            d = os.path.join(ldir, ADAPTER, DEVICE)
            os.makedirs(d, mode=0o700, exist_ok=True)
            lp = os.path.join(d, "info")
            with open(lp, "w") as f:
                f.write(f"backup-{i}")
            os.chmod(lp, 0o600)
            linux_dirs.append((ldir, lp))

            hb = os.path.join(bk_root, f"SYSTEM-2023010{i}-000000")
            with open(hb, "wb") as f:
                f.write(b"hive")
            os.chmod(hb, 0o600)
            hive_bks.append(hb)

        # Reference the oldest linux backup in write_intent (for a second device) and oldest SYSTEM backup
        other_sid = f"{ADAPTER}/11:22:33:44:55:66"
        st = self.sb.state()
        st["write_intent"] = {
            "status": "incomplete",
            "devices": [other_sid],
            "backup_path": hive_bks[0],
        }
        st["devices"][other_sid] = {
            "baseline": OLD,
            "pending": {"direction": "pull", "source_key": NEW, "target_key": OLD,
                        "backup_path": linux_dirs[0][1]},
        }
        with open(os.path.join(self.sb.state_dir, "state.json"), "w") as f:
            json.dump(st, f)

        # Run two pulls in the same frozen second (clock unchanged); other_sid has blocked_intent -> EXIT_NEEDS_ATTENTION
        self.assertEqual(self.tool.EXIT_NEEDS_ATTENTION, self.sb.sync())
        self.assertEqual(NEW, self.sb.ubuntu_key())
        self.sb.windows_hive({DEVICE: OTHER})
        self.assertEqual(self.tool.EXIT_NEEDS_ATTENTION, self.sb.sync())
        self.assertEqual(OTHER, self.sb.ubuntu_key())

        # Referenced oldest linux backup must still exist; unreferenced oldest (index 1) was pruned
        self.assertTrue(os.path.exists(linux_dirs[0][1]))
        self.assertFalse(os.path.exists(linux_dirs[1][0]))
        # Two pulls in the same second produced distinct backup snapshots (neither clobbered)
        same_sec = [b for b in self.sb.backups() if b.startswith("linux-202311")]
        self.assertEqual(2, len(same_sec))


@needs_reged
class BlueZCoordinationAndFailureRecovery(EngineTestCase):
    def test_unchanged_devices_and_windows_exports_never_touch_bluez(self):
        # Unchanged device
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD)
        self.sb.bluez_running = True
        self.sb.bluez_powered = False
        self.assertEqual(0, self.sb.sync())
        self.assertEqual([], self.sb.bluez_actions)
        self.assertTrue(self.sb.bluez_running)
        self.assertFalse(self.sb.bluez_powered)

        # Windows export (Ubuntu newer)
        self.sb.ubuntu_record(NEW)
        self.assertEqual(0, self.sb.sync())
        self.assertEqual(NEW, self.sb.windows_key())
        self.assertEqual([], self.sb.bluez_actions)
        self.assertTrue(self.sb.bluez_running)
        self.assertFalse(self.sb.bluez_powered)

    def test_manual_pull_writes_only_while_bluez_stopped_and_restores_unpowered_state(self):
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD)
        self.sb.bluez_running = True
        self.sb.bluez_powered = False
        self.sb.bluez_auto_enable = True  # simulates BlueZ AutoEnable=true powering adapter on start()

        observed_running_during_write = []
        orig_write = self.tool.write_linux_key

        def spy_write(env, *args, **kwargs):
            observed_running_during_write.append(env.bluez.is_active())
            return orig_write(env, *args, **kwargs)

        with mock.patch.object(self.tool, "write_linux_key", side_effect=spy_write):
            rc = self.sb.sync()

        self.assertEqual(0, rc)
        self.assertEqual([False], observed_running_during_write)
        self.assertEqual(NEW, self.sb.ubuntu_key())
        self.assertTrue(self.sb.bluez_running)
        self.assertFalse(self.sb.bluez_powered)
        self.assertEqual(["stop", "start", f"set_powered:{ADAPTER}:False"], self.sb.bluez_actions)

    def test_stopped_bluetooth_stays_stopped_on_pull(self):
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD)
        self.sb.bluez_running = False
        self.sb.bluez_powered = False

        rc = self.sb.sync()

        self.assertEqual(0, rc)
        self.assertEqual(NEW, self.sb.ubuntu_key())
        self.assertFalse(self.sb.bluez_running)
        self.assertEqual([], self.sb.bluez_actions)

    def test_no_restart_with_running_bluez_defers_write_without_racing_then_applies_when_stopped(self):
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD)
        self.sb.bluez_running = True

        rc = self.sb.sync("--no-restart")

        self.assertEqual(0, rc)
        self.assertEqual(OLD, self.sb.ubuntu_key())
        self.assertEqual([], self.sb.bluez_actions)
        self.assertEqual("pull", self.sb.state()["devices"][SID]["pending"]["direction"])

        # At shutdown/boot when BlueZ is stopped, --no-restart applies cleanly
        self.sb.bluez_running = False
        rc2 = self.sb.sync("--no-restart")
        self.assertEqual(0, rc2)
        self.assertEqual(NEW, self.sb.ubuntu_key())
        self.assertEqual([], self.sb.bluez_actions)
        self.assertIsNone(self.sb.state()["devices"][SID]["pending"])

    def test_record_changing_between_read_and_post_stop_write_aborts_without_overwriting(self):
        info_path = os.path.join(self.sb.bt_dir, ADAPTER, DEVICE, "info")

        # Case A: BlueZ flushes a third key OTHER while stopping
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD)
        self.sb.bluez_running = True
        self.sb.bluez_powered = False

        def flush_other_key():
            self.sb.ubuntu_record(OTHER, name="Flushed")

        self.sb.on_bluez_stop = flush_other_key
        rc = self.sb.sync()
        self.assertEqual(self.tool.EXIT_NEEDS_ATTENTION, rc)
        self.assertEqual(OTHER, self.sb.ubuntu_key())
        self.assertEqual("needs_attention", self.sb.state()["devices"][SID]["outcome"])
        self.assertTrue(self.sb.bluez_running)
        self.assertFalse(self.sb.bluez_powered)

        # Case B: Non-key metadata changes while stopping (Key= stays OLD) -> abort blind overwrite, set pending
        self.setUp()
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(OLD, name="BeforeStop")
        self.sb.baseline(OLD)
        self.sb.bluez_running = True

        def update_name():
            self.sb.ubuntu_record(OLD, name="FlushedByBlueZ")

        self.sb.on_bluez_stop = update_name
        rc_b = self.sb.sync()
        self.assertEqual(0, rc_b)
        self.assertIn("Name=FlushedByBlueZ", self.sb.ubuntu_info())
        self.assertEqual(OLD, self.sb.ubuntu_key())
        self.assertEqual("pull", self.sb.state()["devices"][SID]["pending"]["direction"])

        # Subsequent run reads updated Name=FlushedByBlueZ and writes NEW preserving it
        self.sb.on_bluez_stop = None
        self.assertEqual(0, self.sb.sync())
        self.assertEqual(NEW, self.sb.ubuntu_key())
        self.assertIn("Name=FlushedByBlueZ", self.sb.ubuntu_info())

        # Case C: Info file disappears while stopping -> aborts without recreating
        self.setUp()
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD)
        self.sb.bluez_running = True
        self.sb.on_bluez_stop = lambda: os.unlink(info_path)
        rc_c = self.sb.sync()
        self.assertEqual(0, rc_c)
        self.assertFalse(os.path.exists(info_path))
        self.assertTrue(self.sb.bluez_running)

        # Case D: --create target appears while stopping -> aborts without overwriting
        self.setUp()
        self.sb.windows_hive({DEVICE: NEW})
        os.makedirs(os.path.join(self.sb.bt_dir, ADAPTER), mode=0o700, exist_ok=True)
        self.sb.bluez_running = True
        self.sb.on_bluez_stop = lambda: self.sb.ubuntu_record(OTHER)
        rc_d = self.sb.sync("--create")
        self.assertNotEqual(NEW, self.sb.ubuntu_key())
        self.assertEqual(OTHER, self.sb.ubuntu_key())
        self.assertTrue(self.sb.bluez_running)

    def test_disk_and_permission_failures_still_restore_bluez_state(self):
        # Permission failure (0o555 dev_dir)
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD)
        self.sb.bluez_running = True
        self.sb.bluez_powered = False
        self.sb.bluez_auto_enable = True
        dev_dir = os.path.join(self.sb.bt_dir, ADAPTER, DEVICE)
        os.chmod(dev_dir, 0o555)
        self.addCleanup(os.chmod, dev_dir, 0o700)

        rc = self.sb.sync()
        self.assertEqual(0, rc)
        self.assertEqual(OLD, self.sb.ubuntu_key())
        self.assertEqual("pull", self.sb.state()["devices"][SID]["pending"]["direction"])
        self.assertTrue(self.sb.bluez_running)
        self.assertFalse(self.sb.bluez_powered)

        # Disk full (ENOSPC) during write/replace of Ubuntu info
        os.chmod(dev_dir, 0o700)
        self.sb.bluez_actions.clear()
        orig_replace = os.replace

        def enospc_on_info(src, dst):
            if dst.endswith(os.sep + "info") and self.sb.bt_dir in dst:
                raise OSError(errno.ENOSPC, "No space left on device")
            return orig_replace(src, dst)

        with mock.patch("os.replace", side_effect=enospc_on_info):
            rc2 = self.sb.sync()
        self.assertEqual(0, rc2)
        self.assertEqual(OLD, self.sb.ubuntu_key())
        self.assertEqual("pull", self.sb.state()["devices"][SID]["pending"]["direction"])
        self.assertTrue(self.sb.bluez_running)
        self.assertFalse(self.sb.bluez_powered)

        # Unexpected exception inside write_linux_key still restores BlueZ via finally
        self.sb.bluez_actions.clear()
        with mock.patch.object(self.tool, "write_linux_key", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.sb.sync()
        self.assertTrue(self.sb.bluez_running)
        self.assertFalse(self.sb.bluez_powered)

    def test_interruption_recovery_before_backup_after_backup_and_after_replace_before_baseline(self):
        # 1. Interruption before backup
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD)
        self.sb.bluez_running = True
        self.sb.bluez_powered = False
        with mock.patch.object(self.tool, "_create_verified_linux_backup", side_effect=RuntimeError("crash-before-backup")):
            with self.assertRaises(RuntimeError):
                self.sb.sync()
        self.assertEqual(OLD, self.sb.ubuntu_key())
        self.assertEqual(OLD, self.sb.state()["devices"][SID]["baseline"])
        self.assertTrue(self.sb.bluez_running)
        self.assertFalse(self.sb.bluez_powered)
        self.assertEqual(0, self.sb.sync())
        self.assertEqual(NEW, self.sb.ubuntu_key())
        self.assertEqual(NEW, self.sb.state()["devices"][SID]["baseline"])

        # 2. Interruption after backup, before os.replace on info
        self.setUp()
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD)
        self.sb.bluez_running = True
        orig_replace = os.replace

        def crash_before_info_replace(src, dst):
            if dst.endswith(os.sep + "info") and self.sb.bt_dir in dst:
                raise RuntimeError("crash-after-backup")
            return orig_replace(src, dst)

        with mock.patch("os.replace", side_effect=crash_before_info_replace):
            with self.assertRaises(RuntimeError):
                self.sb.sync()
        self.assertEqual(1, len([b for b in self.sb.backups() if b.startswith("linux-")]))
        self.assertEqual(OLD, self.sb.ubuntu_key())
        self.assertEqual(OLD, self.sb.state()["devices"][SID]["baseline"])
        self.assertTrue(self.sb.bluez_running)
        self.assertEqual(0, self.sb.sync())
        self.assertEqual(NEW, self.sb.ubuntu_key())
        self.assertEqual(NEW, self.sb.state()["devices"][SID]["baseline"])

        # 3. Interruption after os.replace on info, before baseline save_state
        self.setUp()
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD)
        self.sb.bluez_running = True
        with mock.patch.object(self.tool, "save_state", side_effect=RuntimeError("crash-before-baseline")):
            with self.assertRaises(RuntimeError):
                self.sb.sync()
        self.assertEqual(NEW, self.sb.ubuntu_key())
        self.assertEqual(OLD, self.sb.state()["devices"][SID]["baseline"])
        self.assertTrue(self.sb.bluez_running)

        # Next run reconciles w == l == NEW -> advances baseline without touching BlueZ or info
        self.sb.bluez_actions.clear()
        self.assertEqual(0, self.sb.sync())
        self.assertEqual([], self.sb.bluez_actions)
        self.assertEqual(NEW, self.sb.state()["devices"][SID]["baseline"])
        self.assertEqual("in_sync", self.sb.state()["devices"][SID]["outcome"])


