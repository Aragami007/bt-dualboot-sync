"""Complete runs of the sync entry point against disposable Windows and Ubuntu stores.

Each test arranges what the two OSes hold, runs the tool the way a user (or systemd) would,
and asserts only what each OS would see afterwards, the durable state, and the outcome.
These pin the v2 behaviour that the engine refactor must preserve.
"""
import os
import subprocess
import sys
import unittest

from tests.support import ADAPTER, DEVICE, NEW, OLD, OTHER, ROOT, TOOL_PATH, EngineTestCase, needs_reged, read_bytes

SID = f"{ADAPTER}/{DEVICE}"


@needs_reged
class WindowsRepaired(EngineTestCase):
    def test_new_windows_key_replaces_ubuntu_key_and_bluetooth_is_restarted(self):
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(OLD, key_type=5)
        self.sb.baseline(OLD)

        rc = self.sb.sync()

        self.assertEqual(0, rc)
        self.assertEqual(NEW, self.sb.ubuntu_key())
        self.assertIn("Type=5", self.sb.ubuntu_info())       # key type and other fields kept
        self.assertIn("Name=Noise 3", self.sb.ubuntu_info())
        self.assertEqual({SID: NEW}, self.sb.state())
        self.assertEqual(["restart"], self.sb.bluez_actions)
        self.assertEqual(1, len(self.sb.backups()))           # previous Ubuntu record kept

    def test_no_restart_flag_leaves_bluetooth_alone(self):
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD)

        self.sb.sync("--no-restart")

        self.assertEqual(NEW, self.sb.ubuntu_key())
        self.assertEqual([], self.sb.bluez_actions)

    def test_stopped_bluetooth_is_not_started_by_the_pull(self):
        self.sb.bluez_running = False
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD)

        self.sb.sync()

        self.assertEqual(NEW, self.sb.ubuntu_key())
        self.assertEqual([], self.sb.bluez_actions)

    def test_first_run_without_history_takes_the_windows_key(self):
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(OLD)

        self.sb.sync()

        self.assertEqual(NEW, self.sb.ubuntu_key())
        self.assertEqual({SID: NEW}, self.sb.state())


@needs_reged
class UbuntuRepaired(EngineTestCase):
    def test_new_ubuntu_key_is_written_to_windows_with_a_backup(self):
        self.sb.windows_hive({DEVICE: OLD})
        before_hive = read_bytes(self.sb.hive)
        self.sb.ubuntu_record(NEW)
        self.sb.baseline(OLD)

        rc = self.sb.sync()

        self.assertEqual(0, rc)
        self.assertEqual(NEW, self.sb.windows_key())
        self.assertEqual(NEW, self.sb.ubuntu_key())
        self.assertEqual({SID: NEW}, self.sb.state())
        self.assertEqual([], self.sb.bluez_actions)           # exports never restart Bluetooth
        self.assertEqual([(None, True)], self.sb.mounts)       # Windows mounted for writing
        backup, = [b for b in self.sb.backups() if b.startswith("SYSTEM-")]
        self.assertTrue(backup.startswith("SYSTEM-2023"))      # stamped by the injected clock
        self.assertEqual(before_hive, read_bytes(os.path.join(self.sb.state_dir, "backups", backup)))

    def test_hive_not_closed_cleanly_is_left_untouched(self):
        self.sb.windows_hive({DEVICE: OLD}, clean=False)
        self.sb.ubuntu_record(NEW)
        self.sb.baseline(OLD)
        hive_before, info_before = read_bytes(self.sb.hive), self.sb.ubuntu_info()

        rc = self.sb.sync()

        self.assertEqual(0, rc)
        self.assertEqual(hive_before, read_bytes(self.sb.hive))
        self.assertEqual(info_before, self.sb.ubuntu_info())
        self.assertEqual([], self.sb.backups())
        self.assertEqual({SID: OLD}, self.sb.state())          # export still pending, baseline unchanged

    def test_volume_that_is_not_writable_is_left_untouched(self):
        self.sb.volume_writable = False
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(NEW)
        self.sb.baseline(OLD)

        self.sb.sync()

        self.assertEqual(OLD, self.sb.windows_key())
        self.assertEqual([], self.sb.backups())

    def test_pull_only_never_writes_windows_and_never_mounts_it_writable(self):
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(NEW)
        self.sb.baseline(OLD)

        self.sb.sync("--pull-only")

        self.assertEqual(OLD, self.sb.windows_key())
        self.assertEqual([(None, False)], self.sb.mounts)


@needs_reged
class InspectionChangesNothing(EngineTestCase):
    def setUp(self):
        super().setUp()
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD)
        self.before = self.sb.snapshot()

    def test_status_reports_without_changing_anything_or_mounting_writable(self):
        rc = self.sb.sync("--status")

        self.assertEqual(0, rc)
        self.assertNothingChanged(self.before)
        self.assertEqual([(None, False)], self.sb.mounts)
        self.assertEqual([], self.sb.bluez_actions)
        self.assertTrue(any("Windows is newer" in line for line in self.sb.log))

    def test_dry_run_says_what_would_change_but_changes_nothing(self):
        rc = self.sb.sync("--dry-run")

        self.assertEqual(0, rc)
        self.assertNothingChanged(self.before)
        self.assertEqual([(None, False)], self.sb.mounts)
        self.assertEqual([], self.sb.bluez_actions)
        self.assertTrue(any("updating Ubuntu" in line for line in self.sb.log))


@needs_reged
class AlreadyInSync(EngineTestCase):
    def test_matching_keys_write_nothing_and_leave_bluetooth_running(self):
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(NEW)
        self.sb.baseline(NEW)

        rc = self.sb.sync()

        self.assertEqual(0, rc)
        self.assertEqual([], self.sb.bluez_actions)
        self.assertEqual([], self.sb.backups())
        self.assertEqual({SID: NEW}, self.sb.state())


@needs_reged
class DeviceOnlyOnOneSide(EngineTestCase):
    def test_windows_only_device_is_not_added_to_ubuntu_by_default(self):
        self.sb.windows_hive({DEVICE: NEW})
        os.makedirs(os.path.join(self.sb.bt_dir, ADAPTER))

        self.sb.sync()

        self.assertIsNone(self.sb.ubuntu_key())

    def test_create_flag_adds_the_windows_only_device_to_ubuntu(self):
        self.sb.windows_hive({DEVICE: NEW})
        os.makedirs(os.path.join(self.sb.bt_dir, ADAPTER))

        self.sb.sync("--create")

        self.assertEqual(NEW, self.sb.ubuntu_key())
        self.assertEqual({SID: NEW}, self.sb.state())

    def test_ubuntu_only_device_is_never_written_to_windows(self):
        self.sb.windows_hive({})
        self.sb.ubuntu_record(NEW)

        self.sb.sync()

        self.assertIsNone(self.sb.windows_key())


@needs_reged
class WindowsUnavailable(EngineTestCase):
    def test_missing_windows_partition_stops_with_a_message_and_changes_nothing(self):
        self.sb.windows_present = False
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD)
        before = self.sb.snapshot()

        with self.assertRaises(SystemExit) as cm:
            self.sb.sync()

        self.assertIn("No readable Windows partition", str(cm.exception))
        self.assertNothingChanged(before)
        self.assertEqual([], self.sb.bluez_actions)


@needs_reged
class EntryPoints(EngineTestCase):
    def arrange(self):
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD)

    def test_device_flag_selects_the_windows_partition(self):
        self.arrange()

        self.sb.sync("--device", "/dev/sdz9")

        self.assertEqual([("/dev/sdz9", True)], self.sb.mounts)

    def test_engine_called_directly_gives_the_same_result_as_the_command(self):
        self.arrange()

        rc = self.tool.run_sync(self.tool.parse_args([]), self.sb.env())

        self.assertEqual(0, rc)
        self.assertEqual(NEW, self.sb.ubuntu_key())
        self.assertEqual({SID: NEW}, self.sb.state())

    def test_engine_has_no_default_environment_so_it_cannot_reach_the_host(self):
        with self.assertRaises(TypeError):
            self.tool.run_sync(self.tool.parse_args([]))

    def test_every_command_line_flag_is_still_accepted(self):
        a = self.tool.parse_args(["--status", "--dry-run", "--pull-only", "--create",
                                  "--no-restart", "--device", "/dev/x"])
        self.assertEqual((True, True, True, True, True, "/dev/x"),
                         (a.status, a.dry_run, a.pull_only, a.create, a.no_restart, a.device))


class InstalledCommand(unittest.TestCase):
    """The script itself, run as a normal user: it must stop before touching anything."""

    @unittest.skipIf(os.geteuid() == 0, "needs an unprivileged user")
    def test_refuses_to_run_without_root(self):
        env = dict(os.environ, PATH="/nonexistent")
        r = subprocess.run([sys.executable, TOOL_PATH, "--status"], env=env, cwd=ROOT,
                           capture_output=True, text=True)
        self.assertNotEqual(0, r.returncode)
        self.assertIn("run as root", r.stderr)


if __name__ == "__main__":
    unittest.main()
