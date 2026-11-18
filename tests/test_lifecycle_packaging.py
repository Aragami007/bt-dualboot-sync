"""Tests for Issue #10: lifecycle ordering, budgets, install/upgrade, and clean uninstall."""
import configparser
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

from tests.support import ADAPTER, DEVICE, NEW, OLD, OTHER, ROOT, TOOL_PATH, EngineTestCase, needs_reged, read_bytes

SID = f"{ADAPTER}/{DEVICE}"
SERVICE_PATH = os.path.join(ROOT, "bt-dualboot-sync.service")
TRIGGER_SERVICE_PATH = os.path.join(ROOT, "bt-dualboot-sync-trigger.service")
INSTALL_SH = os.path.join(ROOT, "install.sh")
UNINSTALL_SH = os.path.join(ROOT, "uninstall.sh")


def _parse_unit_file(path):
    cp = configparser.ConfigParser(interpolation=None, strict=False)
    cp.optionxform = str
    with open(path, encoding="utf-8") as f:
        cp.read_file(f)
    return cp


class SystemdUnitLifecycleTests(unittest.TestCase):
    def test_service_unit_defines_boot_shutdown_ordering_and_exit_statuses(self):
        cp = _parse_unit_file(SERVICE_PATH)
        unit = cp["Unit"]
        svc = cp["Service"]
        inst = cp["Install"]

        before = unit.get("Before", "").split()
        after = unit.get("After", "").split()
        self.assertIn("bluetooth.service", before)
        self.assertIn("local-fs.target", after)
        self.assertNotIn("ConditionPathIsDirectory", unit)

        self.assertEqual("oneshot", svc.get("Type"))
        self.assertEqual("yes", svc.get("RemainAfterExit"))
        self.assertEqual("/usr/local/sbin/bt-dualboot-sync --boot", svc.get("ExecStart"))
        self.assertEqual("/usr/local/sbin/bt-dualboot-sync --shutdown", svc.get("ExecStop"))
        self.assertEqual({"0", "1", "2", "3"}, set(svc.get("SuccessExitStatus", "").split()))

        wanted_by = inst.get("WantedBy", "").split()
        self.assertIn("bluetooth.service", wanted_by)
        self.assertIn("multi-user.target", wanted_by)

    def test_trigger_service_unit_orders_after_bluetooth_and_runs_sleeping_watcher(self):
        cp = _parse_unit_file(TRIGGER_SERVICE_PATH)
        unit = cp["Unit"]
        svc = cp["Service"]
        inst = cp["Install"]

        after = unit.get("After", "").split()
        part_of = unit.get("PartOf", "").split()
        self.assertIn("bluetooth.service", after)
        self.assertIn("bt-dualboot-sync.service", after)
        self.assertIn("bluetooth.service", part_of)

        self.assertEqual("simple", svc.get("Type"))
        self.assertEqual("/usr/local/sbin/bt-dualboot-sync --watch-pairing", svc.get("ExecStart"))

        wanted_by = inst.get("WantedBy", "").split()
        self.assertIn("bluetooth.service", wanted_by)
        self.assertIn("multi-user.target", wanted_by)


@needs_reged
class BootAndShutdownEngineLifecycleTests(EngineTestCase):
    def test_boot_with_disabled_bluetooth_and_missing_bt_dir_succeeds_and_allows_shutdown(self):
        # 1) Missing /var/lib/bluetooth and disabled BlueZ: neither boot nor shutdown fails.
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.bluez_running = False
        self.sb.boot_id = "boot-missing-bt-dir"
        self.assertFalse(os.path.exists(self.sb.bt_dir))

        self.assertEqual(0, self.sb.sync("--boot"))
        self.assertEqual([], self.sb.bluez_actions)
        self.assertFalse(self.sb.bluez_running)
        self.assertEqual("boot-missing-bt-dir", self.sb.state()["boot_id"])
        self.assertEqual(0, self.sb.sync("--shutdown"))
        self.assertEqual([], self.sb.bluez_actions)

        # 2) Existing records with BlueZ disabled: boot pulls and shutdown pushes without starting BlueZ.
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD, boot_id="boot-prev")
        self.sb.boot_id = "boot-disabled-bt"
        self.assertEqual(0, self.sb.sync("--boot"))
        self.assertEqual(NEW, self.sb.ubuntu_key())
        self.assertEqual([], self.sb.bluez_actions)
        self.assertFalse(self.sb.bluez_running)

        self.sb.ubuntu_record(OTHER)
        self.assertEqual(0, self.sb.sync("--shutdown"))
        self.assertEqual(OTHER, self.sb.windows_key())
        self.assertEqual([], self.sb.bluez_actions)
        self.assertFalse(self.sb.bluez_running)

    def test_boot_with_unavailable_windows_records_boot_snapshot_and_shutdown_exports(self):
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD, boot_id="boot-prev")
        self.sb.boot_id = "boot-no-win"
        self.sb.windows_present = False
        self.sb.bluez_running = False

        with self.assertRaises(SystemExit) as cm:
            self.sb.sync("--boot")
        self.assertTrue(str(cm.exception))

        st = self.sb.state()
        self.assertEqual("boot-no-win", st["boot_id"])
        self.assertEqual(OLD, st["session_snapshot"][SID]["boot_ubuntu_key"])

        # User re-pairs in Ubuntu while running, then shuts down with Windows available.
        self.sb.ubuntu_record(NEW)
        self.sb.windows_present = True
        self.sb.windows_hive({DEVICE: OLD})
        rc_stop = self.sb.sync("--shutdown")

        self.assertEqual(0, rc_stop)
        self.assertEqual(NEW, self.sb.windows_key())
        self.assertEqual(NEW, self.sb.ubuntu_key())

    def test_boot_and_shutdown_invoke_same_engine_and_exclusive_lock(self):
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(OLD)
        self.sb.bluez_running = False

        lock_events = []

        class RecordingLock:
            def __init__(self, state_dir):
                self.state_dir = state_dir

            def __enter__(self):
                lock_events.append("enter")
                return os.path.join(self.state_dir, "sync.lock")

            def __exit__(self, *exc):
                lock_events.append("exit")
                return False

        self.sb.lock_fn = RecordingLock
        self.assertEqual(0, self.sb.sync("--boot"))
        self.assertEqual(["enter", "exit"], lock_events)

        self.assertEqual(0, self.sb.sync("--shutdown"))
        self.assertEqual(["enter", "exit", "enter", "exit"], lock_events)

        # When lock is busy, --boot returns EXIT_BUSY (2), which SuccessExitStatus allows.
        os.makedirs(self.sb.state_dir, mode=0o700, exist_ok=True)
        with self.tool.exclusive_sync_lock(self.sb.state_dir, timeout=0.0):
            self.sb.lock_fn = None
            self.sb.lock_timeout = 0.0
            rc_busy = self.sb.sync("--boot")
        self.assertEqual(self.tool.EXIT_BUSY, rc_busy)


@needs_reged
class AttemptBudgetAndSubprocessTimeoutTests(EngineTestCase):
    def test_boot_and_shutdown_default_to_ten_second_budget_and_pass_bounded_timeouts(self):
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(NEW)
        self.sb.baseline(OLD, boot_id="boot-1")
        self.sb.boot_id = "boot-1"
        self.sb.bluez_running = False

        seen_timeouts = []
        env = self.sb.env()
        orig_run = env.run

        def recording_run(cmd, **kw):
            seen_timeouts.append((cmd[0], kw.get("timeout")))
            return orig_run(cmd, **kw)

        env.run = recording_run
        rc = self.tool.main(["--shutdown"], env)

        self.assertEqual(0, rc)
        self.assertEqual(NEW, self.sb.windows_key())
        self.assertTrue(seen_timeouts)
        for tool_name, timeout_val in seen_timeouts:
            self.assertIsNotNone(timeout_val, f"{tool_name} ran without bounded timeout")
            self.assertGreater(timeout_val, 0.0)
            self.assertLessEqual(timeout_val, 10.0)

    def test_subprocess_timeout_fails_closed_without_corruption_and_runs_cleanup(self):
        self.sb.windows_hive({DEVICE: OLD})
        hive_before = read_bytes(self.sb.hive)
        self.sb.ubuntu_record(NEW)
        self.sb.baseline(OLD, boot_id="boot-1")
        self.sb.boot_id = "boot-2"
        self.sb.bluez_running = False

        env = self.sb.env()

        def timeout_run(cmd, **kw):
            raise subprocess.TimeoutExpired(cmd, kw.get("timeout", 10.0))

        env.run = timeout_run
        rc = self.tool.main(["--boot"], env)

        self.assertEqual(self.tool.EXIT_ERROR, rc)
        self.assertEqual(hive_before, read_bytes(self.sb.hive))
        self.assertEqual([], self.sb.backups())
        st = self.sb.state()
        self.assertEqual("boot-2", st["boot_id"])
        self.assertEqual(NEW, st["session_snapshot"][SID]["boot_ubuntu_key"])

    def test_near_deadline_avoids_starting_new_windows_backup_intent_or_patch(self):
        self.sb.windows_hive({DEVICE: OLD})
        hive_before = read_bytes(self.sb.hive)
        self.sb.ubuntu_record(NEW)
        self.sb.baseline(OLD, boot_id="boot-1")
        self.sb.boot_id = "boot-1"
        self.sb.bluez_running = False

        env = self.sb.env()
        orig_run = env.run
        call_count = [0]

        # Start at t=0, advance past 8.5s (leaving 1.5s < 2.0s reserve) as reged runs during scan.
        def advancing_now():
            return self.sb.clock

        def slow_run(cmd, **kw):
            call_count[0] += 1
            if cmd[0] == "reged":
                self.sb.clock += 4.5
            return orig_run(cmd, **kw)

        env.now = advancing_now
        env.run = slow_run

        rc = self.tool.main(["--shutdown", "--budget-seconds", "10"], env)

        self.assertEqual(0, rc)
        self.assertEqual(hive_before, read_bytes(self.sb.hive))
        self.assertEqual([], self.sb.backups())
        st = self.sb.state()
        self.assertIsNone(st["write_intent"])
        self.assertEqual("push", st["devices"][SID]["pending"]["direction"])
        self.assertEqual("pending", st["last_outcome"])
        self.assertIn("deadline", "\n".join(self.sb.log).lower())

    def test_near_deadline_after_rehearsal_avoids_backup_intent_and_patch(self):
        self.sb.windows_hive({DEVICE: OLD})
        hive_before = read_bytes(self.sb.hive)
        self.sb.ubuntu_record(NEW)
        self.sb.baseline(OLD, boot_id="boot-1")
        self.sb.boot_id = "boot-1"
        self.sb.bluez_running = False

        env = self.sb.env()
        orig_run = env.run

        def slow_rehearsal_run(cmd, **kw):
            # Advance 2.2s per reged call: first 2 scan calls = 4.4s (push_to_windows starts),
            # then 3 rehearsal calls push elapsed past 8.0s before backup/write_intent/patch.
            if cmd[0] == "reged":
                self.sb.clock += 2.2
            return orig_run(cmd, **kw)

        env.run = slow_rehearsal_run
        rc = self.tool.main(["--shutdown", "--budget-seconds", "10"], env)

        self.assertEqual(0, rc)
        self.assertEqual(hive_before, read_bytes(self.sb.hive))
        self.assertEqual([], self.sb.backups())
        st = self.sb.state()
        self.assertIsNone(st["write_intent"])
        self.assertEqual("push", st["devices"][SID]["pending"]["direction"])
        self.assertEqual("pending", st["last_outcome"])

    def test_near_deadline_avoids_stopping_bluez_or_writing_ubuntu_record(self):
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD, boot_id="boot-1")
        self.sb.boot_id = "boot-2"
        self.sb.bluez_running = True

        env = self.sb.env()
        orig_run = env.run

        def slow_run(cmd, **kw):
            if cmd[0] == "reged":
                self.sb.clock += 4.5
            return orig_run(cmd, **kw)

        env.run = slow_run
        rc = self.tool.main(["--budget-seconds", "10"], env)

        self.assertEqual(0, rc)
        self.assertEqual(OLD, self.sb.ubuntu_key())
        self.assertEqual([], self.sb.bluez_actions)
        self.assertEqual([], self.sb.backups())
        st = self.sb.state()
        self.assertEqual("pull", st["devices"][SID]["pending"]["direction"])
        self.assertEqual("pending", st["last_outcome"])

    def test_cleanup_umount_runs_with_bounded_timeout_even_after_budget_expires(self):
        mod = self.tool
        calls = []

        def fake_run(cmd, **kw):
            calls.append((cmd, kw.get("timeout")))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with tempfile.TemporaryDirectory() as mnt_dir:
            wm = mod.WindowsMount(device="/dev/fake1", write=False, run_fn=fake_run)
            wm.tmp = mnt_dir
            wm.__exit__(None, None, None)

        self.assertEqual(["sync", "umount"], [c[0][0] for c in calls])
        for cmd, tout in calls:
            self.assertIsNotNone(tout, f"cleanup command {cmd} missing bounded timeout")
            self.assertGreater(tout, 0.0)
            self.assertLessEqual(tout, 10.0)

    def test_windows_mount_timeout_in_ntfs_partitions_and_post_mount_cleans_up_and_records_boot_snapshot(self):
        mod = self.tool
        # 1) lsblk TimeoutExpired inside WindowsMount.__enter__ during --boot must record boot snapshot.
        self.sb.ubuntu_record(NEW)
        self.sb.baseline(OLD, boot_id="boot-prev")
        self.sb.boot_id = "boot-lsblk-timeout"
        self.sb.bluez_running = False

        env = self.sb.env()
        env.discover_volumes = None
        env.mount = mod.WindowsMount

        def lsblk_timeout_run(cmd, **kw):
            if cmd[0] == "lsblk":
                raise subprocess.TimeoutExpired(cmd, kw.get("timeout", 10.0))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        env.run = lsblk_timeout_run
        with self.assertRaises(SystemExit):
            mod.main(["--boot"], env)

        st = self.sb.state()
        self.assertEqual("boot-lsblk-timeout", st["boot_id"])
        self.assertEqual(NEW, st["session_snapshot"][SID]["boot_ubuntu_key"])

        # 2) Post-mount error / TimeoutExpired inside WindowsMount.__enter__ must unmount and remove tmpdir.
        created_tmps = []
        umounted = []
        lsblk_calls = [0]
        orig_mkdtemp = tempfile.mkdtemp

        def tracking_mkdtemp(**kw):
            d = orig_mkdtemp(**kw)
            created_tmps.append(d)
            return d

        def post_mount_timeout_run(cmd, **kw):
            if cmd[0] == "lsblk":
                lsblk_calls[0] += 1
                if lsblk_calls[0] == 1:
                    payload = '{"blockdevices": [{"name": "/dev/nvme0n1p3", "fstype": "ntfs", "uuid": "W1", "partuuid": "P1", "mountpoint": null}]}'
                    return subprocess.CompletedProcess(cmd, 0, payload, "")
                raise subprocess.TimeoutExpired(cmd, kw.get("timeout", 10.0))
            if cmd[0] == "ntfsinfo":
                return subprocess.CompletedProcess(cmd, 0, "Volume Flags: 0x0000\n", "")
            if cmd[0] == "mount":
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[0] == "umount":
                umounted.append(cmd[1])
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        # Case 2a: _populate_identity hits TimeoutExpired after find_hive succeeds -> handled without crashing.
        with unittest.mock.patch.object(mod.tempfile, "mkdtemp", tracking_mkdtemp), \
             unittest.mock.patch.object(mod, "find_hive", return_value=self.sb.hive):
            wm = mod.WindowsMount(write=False, run_fn=post_mount_timeout_run)
            with wm as mounted:
                self.assertIsNone(mounted.installation_id)
                self.assertEqual(self.sb.hive, mounted.hive)
            self.assertEqual(created_tmps, umounted)
            self.assertFalse(os.path.exists(created_tmps[-1]))

        # Case 2b: unexpected exception after mount (e.g. find_hive raises TimeoutExpired) -> unmounts & cleans tmp.
        created_tmps.clear()
        umounted.clear()
        lsblk_calls[0] = 0
        with unittest.mock.patch.object(mod.tempfile, "mkdtemp", tracking_mkdtemp), \
             unittest.mock.patch.object(mod, "find_hive", side_effect=subprocess.TimeoutExpired(["mount"], 10.0)):
            wm2 = mod.WindowsMount(write=False, run_fn=post_mount_timeout_run)
            with self.assertRaises(subprocess.TimeoutExpired):
                wm2.__enter__()
            self.assertEqual(created_tmps, umounted)
            self.assertFalse(os.path.exists(created_tmps[-1]))


@needs_reged
class InstallUpgradeAndUninstallEngineTests(EngineTestCase):
    def test_install_init_migrates_v2_preserves_private_backups_and_settings_and_records_installation(self):
        self.sb.installation_id = None
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(OLD)
        self.sb.v2_baseline(OLD)
        self.sb.volumes = [
            {"device": "/dev/nvme0n1p3", "fstype": "ntfs", "uuid": "WIN-UPG-1", "partuuid": "P-UPG-1", "has_windows": True},
        ]

        # Pre-existing settings, private backups (with overly broad modes), and leftover skip-stop flag.
        os.makedirs(self.sb.state_dir, mode=0o755, exist_ok=True)
        os.chmod(self.sb.state_dir, 0o755)
        with open(os.path.join(self.sb.state_dir, "settings.json"), "w", encoding="utf-8") as f:
            f.write('{"pull_only": true}\n')
        os.chmod(os.path.join(self.sb.state_dir, "settings.json"), 0o644)

        bk_dir = os.path.join(self.sb.state_dir, "backups")
        os.makedirs(bk_dir, mode=0o755, exist_ok=True)
        os.chmod(bk_dir, 0o755)
        bk_file = os.path.join(bk_dir, "SYSTEM-20260101-000000")
        with open(bk_file, "wb") as f:
            f.write(b"v2-backup-bytes")
        os.chmod(bk_file, 0o644)

        skip_flag = os.path.join(self.sb.state_dir, "uninstall-skip-stop")
        with open(skip_flag, "w", encoding="utf-8") as f:
            f.write("1\n")

        rc = self.sb.sync("--install-init")

        self.assertEqual(0, rc)
        self.assertFalse(os.path.lexists(skip_flag))
        st = self.sb.state()
        self.assertEqual(4, st["version"])
        self.assertEqual("uuid:WIN-UPG-1", st["installation_id"])
        self.assertEqual(OLD, st["devices"][SID]["baseline"])

        # Settings and backups preserved with tightened private permissions (0700 / 0600).
        with open(os.path.join(self.sb.state_dir, "settings.json"), encoding="utf-8") as f:
            self.assertIn('"pull_only": true', f.read())
        self.assertEqual(b"v2-backup-bytes", read_bytes(bk_file))
        self.assertEqual(0o700, stat.S_IMODE(os.stat(self.sb.state_dir).st_mode))
        self.assertEqual(0o700, stat.S_IMODE(os.stat(bk_dir).st_mode))
        self.assertEqual(0o600, stat.S_IMODE(os.stat(bk_file).st_mode))
        self.assertEqual(0o600, stat.S_IMODE(os.stat(os.path.join(self.sb.state_dir, "settings.json")).st_mode))
        self.assertEqual(0o600, stat.S_IMODE(os.stat(os.path.join(self.sb.state_dir, "state.json")).st_mode))

        # Status reports cleanly after install-init.
        self.sb.log.clear()
        rc_status = self.sb.sync("--status")
        self.assertEqual(0, rc_status)
        joined = "\n".join(self.sb.log)
        self.assertIn("uuid:WIN-UPG-1", joined)
        self.assertIn("enabled (persistent)", joined)

    def test_install_init_does_not_blindly_overwrite_uncorroborated_v2_or_ambiguous_windows(self):
        # 1) Uncorroborated v2 baseline with conflicting W and U must become needs_attention without writes.
        self.sb.windows_hive({DEVICE: NEW})
        hive_before = read_bytes(self.sb.hive)
        self.sb.ubuntu_record(OTHER)
        self.sb.v2_baseline(OLD)

        rc = self.sb.sync("--install-init")

        self.assertEqual(self.tool.EXIT_NEEDS_ATTENTION, rc)
        self.assertEqual(hive_before, read_bytes(self.sb.hive))
        self.assertEqual(OTHER, self.sb.ubuntu_key())
        self.assertIsNone(self.sb.state()["devices"][SID]["baseline"])

    def test_shutdown_skips_sync_when_uninstall_skip_stop_flag_is_present(self):
        self.sb.windows_hive({DEVICE: OLD})
        hive_before = read_bytes(self.sb.hive)
        self.sb.ubuntu_record(NEW)
        self.sb.baseline(OLD, boot_id="boot-1")
        self.sb.boot_id = "boot-1"
        self.sb.bluez_running = False

        os.makedirs(self.sb.state_dir, mode=0o700, exist_ok=True)
        with open(os.path.join(self.sb.state_dir, "uninstall-skip-stop"), "w", encoding="utf-8") as f:
            f.write("1\n")

        rc = self.sb.sync("--shutdown")

        self.assertEqual(0, rc)
        self.assertEqual([], self.sb.mounts)
        self.assertEqual([], self.sb.bluez_actions)
        self.assertEqual(hive_before, read_bytes(self.sb.hive))
        self.assertIn("skip-stop", "\n".join(self.sb.log).lower())


class PackagingScriptsDisposableTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="btsync-pkg-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.destdir = os.path.join(self.tmp, "root")
        self.bindir = os.path.join(self.tmp, "bin")
        self.log_file = os.path.join(self.tmp, "systemctl.log")
        self.cli_log = os.path.join(self.tmp, "cli.log")
        os.makedirs(self.destdir)
        os.makedirs(self.bindir)

        # Mock systemctl that records calls and checks skip-stop flag before stop.
        self.systemctl_spy = os.path.join(self.bindir, "systemctl")
        with open(self.systemctl_spy, "w", encoding="utf-8") as f:
            f.write(
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                f'echo "$*" >> "{self.log_file}"\n'
                'if [ "${1:-}" = "stop" ] && [ "${REQUIRE_SKIP_STOP:-0}" = "1" ]; then\n'
                f'  test -e "{self.destdir}/var/lib/bt-dualboot-sync/uninstall-skip-stop"\n'
                "fi\n"
            )
        os.chmod(self.systemctl_spy, 0o755)

        self.cli_spy = os.path.join(self.bindir, "bt-sync-cli-spy")
        with open(self.cli_spy, "w", encoding="utf-8") as f:
            f.write(
                "#!/usr/bin/env bash\n"
                f'echo "$*" >> "{self.cli_log}"\n'
            )
        os.chmod(self.cli_spy, 0o755)

    def _run_script(self, script, args=(), extra_env=None):
        env = os.environ.copy()
        env["DESTDIR"] = self.destdir
        env["BT_SYNC_SYSTEMCTL"] = self.systemctl_spy
        env["BT_SYNC_CLI"] = self.cli_spy
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            ["bash", script, *args],
            cwd=ROOT,
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    def test_installed_sbin_imports_win_patch_from_lib_dir(self):
        res = self._run_script(INSTALL_SH)
        self.assertEqual(0, res.returncode, res.stderr)

        sbin_bin = os.path.join(self.destdir, "usr/local/sbin/bt-dualboot-sync")
        lib_wp = os.path.join(self.destdir, "usr/local/lib/bt-dualboot-sync/win_patch.py")
        unit_file = os.path.join(self.destdir, "etc/systemd/system/bt-dualboot-sync.service")
        trigger_unit_file = os.path.join(self.destdir, "etc/systemd/system/bt-dualboot-sync-trigger.service")
        self.assertTrue(os.path.isfile(sbin_bin))
        self.assertTrue(os.path.isfile(lib_wp))
        self.assertTrue(os.path.isfile(unit_file))
        self.assertTrue(os.path.isfile(trigger_unit_file))
        self.assertEqual(0o755, stat.S_IMODE(os.stat(sbin_bin).st_mode))
        self.assertEqual(0o644, stat.S_IMODE(os.stat(lib_wp).st_mode))
        self.assertEqual(0o644, stat.S_IMODE(os.stat(unit_file).st_mode))
        self.assertEqual(0o644, stat.S_IMODE(os.stat(trigger_unit_file).st_mode))

        # Executing the installed binary from /usr/local/sbin (without win_patch.py in sbin) must import win_patch.
        help_res = subprocess.run(
            [sys.executable, sbin_bin, "--help"],
            cwd=self.tmp,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.assertEqual(0, help_res.returncode, help_res.stderr)
        self.assertIn("--install-init", help_res.stdout)
        self.assertIn("--boot", help_res.stdout)
        self.assertIn("--shutdown", help_res.stdout)
        self.assertIn("--watch-pairing", help_res.stdout)
        self.assertIn("--pairing-trigger", help_res.stdout)
        self.assertIn("--retry-pending", help_res.stdout)

    def test_install_clears_skip_stop_runs_init_systemd_and_status(self):
        state_dir = os.path.join(self.destdir, "var/lib/bt-dualboot-sync")
        os.makedirs(state_dir, mode=0o700)
        skip_flag = os.path.join(state_dir, "uninstall-skip-stop")
        with open(skip_flag, "w", encoding="utf-8") as f:
            f.write("1\n")

        res = self._run_script(INSTALL_SH)
        self.assertEqual(0, res.returncode, res.stderr)
        self.assertFalse(os.path.lexists(skip_flag))

        with open(self.log_file, encoding="utf-8") as f:
            sc_lines = f.read().splitlines()
        self.assertEqual(
            [
                "daemon-reload",
                "enable bt-dualboot-sync.service bt-dualboot-sync-trigger.service",
                "restart bt-dualboot-sync.service",
                "restart bt-dualboot-sync-trigger.service",
            ],
            sc_lines,
        )
        with open(self.cli_log, encoding="utf-8") as f:
            cli_lines = f.read().splitlines()
        self.assertEqual(["--install-init", "--status"], cli_lines)

    def test_uninstall_writes_skip_stop_before_stopping_removes_hooks_and_retains_state(self):
        res_in = self._run_script(INSTALL_SH)
        self.assertEqual(0, res_in.returncode, res_in.stderr)

        # Simulate enabled wants symlinks and existing state/backups/settings.
        wants_dir = os.path.join(self.destdir, "etc/systemd/system/bluetooth.service.wants")
        os.makedirs(wants_dir, exist_ok=True)
        os.symlink("../bt-dualboot-sync.service", os.path.join(wants_dir, "bt-dualboot-sync.service"))
        os.symlink("../bt-dualboot-sync-trigger.service", os.path.join(wants_dir, "bt-dualboot-sync-trigger.service"))

        state_dir = os.path.join(self.destdir, "var/lib/bt-dualboot-sync")
        bk_dir = os.path.join(state_dir, "backups")
        os.makedirs(bk_dir, mode=0o700, exist_ok=True)
        with open(os.path.join(state_dir, "state.json"), "w", encoding="utf-8") as f:
            f.write('{"version": 4}\n')
        with open(os.path.join(state_dir, "settings.json"), "w", encoding="utf-8") as f:
            f.write('{"pull_only": true}\n')
        with open(os.path.join(bk_dir, "SYSTEM-keep"), "wb") as f:
            f.write(b"backup")

        open(self.log_file, "w").close()
        res_un = self._run_script(UNINSTALL_SH, extra_env={"REQUIRE_SKIP_STOP": "1"})
        self.assertEqual(0, res_un.returncode, res_un.stderr)

        with open(self.log_file, encoding="utf-8") as f:
            sc_lines = f.read().splitlines()
        self.assertEqual(
            [
                "stop bt-dualboot-sync-trigger.service",
                "disable bt-dualboot-sync-trigger.service",
                "stop bt-dualboot-sync-retry.timer",
                "stop bt-dualboot-sync-retry.service",
                "reset-failed bt-dualboot-sync-retry.timer bt-dualboot-sync-retry.service",
                "stop bt-dualboot-sync-retry-next.timer",
                "stop bt-dualboot-sync-retry-next.service",
                "reset-failed bt-dualboot-sync-retry-next.timer bt-dualboot-sync-retry-next.service",
                "stop bt-dualboot-sync.service",
                "disable bt-dualboot-sync.service",
                "daemon-reload",
            ],
            sc_lines,
        )
        # Units, wants symlinks, sbin binary, and lib dir are all gone.
        self.assertFalse(os.path.lexists(os.path.join(self.destdir, "etc/systemd/system/bt-dualboot-sync.service")))
        self.assertFalse(os.path.lexists(os.path.join(self.destdir, "etc/systemd/system/bt-dualboot-sync-trigger.service")))
        self.assertFalse(os.path.lexists(os.path.join(wants_dir, "bt-dualboot-sync.service")))
        self.assertFalse(os.path.lexists(os.path.join(wants_dir, "bt-dualboot-sync-trigger.service")))
        self.assertFalse(os.path.lexists(os.path.join(self.destdir, "usr/local/sbin/bt-dualboot-sync")))
        self.assertFalse(os.path.lexists(os.path.join(self.destdir, "usr/local/lib/bt-dualboot-sync")))

        # Temporary skip-stop flag removed, but state, settings, and backups are retained.
        self.assertFalse(os.path.lexists(os.path.join(state_dir, "uninstall-skip-stop")))
        self.assertTrue(os.path.isfile(os.path.join(state_dir, "state.json")))
        self.assertTrue(os.path.isfile(os.path.join(state_dir, "settings.json")))
        self.assertTrue(os.path.isfile(os.path.join(bk_dir, "SYSTEM-keep")))
        self.assertIn("/var/lib/bt-dualboot-sync/", res_un.stdout)
        self.assertNotIn(".btsync-backups", res_un.stdout)

    def test_uninstall_purge_removes_state_and_backups(self):
        self._run_script(INSTALL_SH)
        state_dir = os.path.join(self.destdir, "var/lib/bt-dualboot-sync")
        os.makedirs(os.path.join(state_dir, "backups"), mode=0o700, exist_ok=True)
        with open(os.path.join(state_dir, "state.json"), "w", encoding="utf-8") as f:
            f.write('{"version": 4}\n')

        res_un = self._run_script(UNINSTALL_SH, args=("--purge",), extra_env={"REQUIRE_SKIP_STOP": "1"})
        self.assertEqual(0, res_un.returncode, res_un.stderr)
        self.assertFalse(os.path.lexists(state_dir))

    def test_install_and_uninstall_refuse_unprivileged_without_destdir(self):
        if os.geteuid() == 0:
            self.skipTest("running as root")
        for script in (INSTALL_SH, UNINSTALL_SH):
            res = subprocess.run(
                ["bash", script],
                cwd=ROOT,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            self.assertNotEqual(0, res.returncode)
            self.assertIn("sudo", res.stdout + res.stderr)
