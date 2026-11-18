"""Complete runs of the sync entry point against disposable Windows and Ubuntu stores.

Each test arranges what the two OSes hold, runs the tool the way a user (or systemd) would,
and asserts only what each OS would see afterwards, the durable state, and the outcome.
These pin the v2 behaviour that the engine refactor must preserve.
"""
import json
import os
import stat
import subprocess
import sys
import unittest

from tests.hive_builder import Key, build_hive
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
        self.assertEqual(NEW, self.sb.state()["devices"][SID]["baseline"])
        self.assertEqual(["stop", "start", f"set_powered:{ADAPTER}:True"], self.sb.bluez_actions)
        self.assertEqual(1, len(self.sb.backups()))           # previous Ubuntu record kept

    def test_no_restart_flag_leaves_bluetooth_alone(self):
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD)

        # With BlueZ running, --no-restart refuses to race or stop BlueZ (defers as pending pull)
        self.sb.sync("--no-restart")
        self.assertEqual(OLD, self.sb.ubuntu_key())
        self.assertEqual([], self.sb.bluez_actions)
        self.assertEqual("pull", self.sb.state()["devices"][SID]["pending"]["direction"])

        # With BlueZ stopped (boot/shutdown), --no-restart writes cleanly without starting BlueZ
        self.sb.bluez_running = False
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

    def test_first_run_without_history_reports_needs_attention_and_writes_nothing(self):
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(OLD)

        rc = self.sb.sync()

        self.assertNotEqual(0, rc)
        self.assertEqual(OLD, self.sb.ubuntu_key())
        self.assertEqual(NEW, self.sb.windows_key())
        self.assertEqual([], self.sb.bluez_actions)
        self.assertEqual([], self.sb.backups())
        self.assertIsNone(self.sb.state()["devices"][SID]["baseline"])
        self.assertEqual("needs_attention", self.sb.state()["devices"][SID]["outcome"])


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
        self.assertEqual(NEW, self.sb.state()["devices"][SID]["baseline"])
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
        self.assertEqual(OLD, self.sb.state()["devices"][SID]["baseline"])  # export still pending, baseline unchanged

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
        self.assertEqual(NEW, self.sb.state()["devices"][SID]["baseline"])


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
        self.assertEqual(NEW, self.sb.state()["devices"][SID]["baseline"])

    def test_ubuntu_only_device_is_never_written_to_windows(self):
        self.sb.windows_hive({})
        self.sb.ubuntu_record(NEW)

        self.sb.sync()

        self.assertIsNone(self.sb.windows_key())


@needs_reged
class WindowsUnavailable(EngineTestCase):
    def test_missing_windows_partition_on_boot_records_snapshot_and_leaves_os_stores_untouched(self):
        self.sb.windows_present = False
        self.sb.boot_id = "boot-1"
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD)
        hive_before, info_before = read_bytes(self.sb.hive), self.sb.ubuntu_info()

        with self.assertRaises(SystemExit) as cm:
            self.sb.sync()

        self.assertIn("No readable Windows partition", str(cm.exception))
        self.assertEqual(hive_before, read_bytes(self.sb.hive))
        self.assertEqual(info_before, self.sb.ubuntu_info())
        self.assertEqual([], self.sb.bluez_actions)
        st = self.sb.state()
        self.assertEqual("boot-1", st["boot_id"])
        self.assertEqual(OLD, st["session_snapshot"][SID]["ubuntu_key"])
        self.assertIsNone(st["session_snapshot"][SID]["windows_key"])

    def test_missing_windows_partition_within_same_boot_changes_nothing(self):
        self.sb.windows_present = False
        self.sb.boot_id = "boot-1"
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD, boot_id="boot-1")
        before = self.sb.snapshot()

        with self.assertRaises(SystemExit) as cm:
            self.sb.sync()

        self.assertIn("No readable Windows partition", str(cm.exception))
        after = self.sb.snapshot()
        after.pop(os.path.join(self.sb.state_dir, "sync.lock"), None)
        self.assertEqual(before, after)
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
        self.assertEqual(NEW, self.sb.state()["devices"][SID]["baseline"])

    def test_engine_has_no_default_environment_so_it_cannot_reach_the_host(self):
        with self.assertRaises(TypeError):
            self.tool.run_sync(self.tool.parse_args([]))

    def test_every_command_line_flag_is_still_accepted(self):
        a = self.tool.parse_args(["--status", "--dry-run", "--pull-only", "--create",
                                  "--no-restart", "--device", "/dev/x"])
        self.assertEqual((True, True, True, True, True, "/dev/x"),
                         (a.status, a.dry_run, a.pull_only, a.create, a.no_restart, a.device))


@needs_reged
class StatePersistenceAndMigration(EngineTestCase):
    def test_state_is_versioned_with_private_permissions_and_atomic_write(self):
        os.makedirs(self.sb.state_dir, mode=0o755)
        os.chmod(self.sb.state_dir, 0o755)
        self.sb.installation_id = "win-vol-1"
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(NEW)

        rc = self.sb.sync()

        self.assertEqual(0, rc)
        st = self.sb.state()
        self.assertEqual(4, st["version"])
        self.assertEqual("win-vol-1", st["installation_id"])
        self.assertEqual("boot-1", st["boot_id"])
        self.assertEqual(NEW, st["devices"][SID]["baseline"])
        self.assertEqual(NEW, st["devices"][SID]["pre_reconciliation"]["ubuntu_key"])
        self.assertEqual(NEW, st["devices"][SID]["pre_reconciliation"]["windows_key"])
        self.assertEqual(NEW, st["session_snapshot"][SID]["ubuntu_key"])
        self.assertEqual(0o700, stat.S_IMODE(os.stat(self.sb.state_dir).st_mode))
        self.assertEqual(0o600, stat.S_IMODE(os.stat(os.path.join(self.sb.state_dir, "state.json")).st_mode))
        self.assertEqual(0o600, stat.S_IMODE(os.stat(os.path.join(self.sb.state_dir, "sync.lock")).st_mode))
        self.assertEqual(["state.json", "sync.lock"], sorted(os.listdir(self.sb.state_dir)))

    def test_v2_baseline_is_dropped_when_uncorroborated_by_current_records(self):
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(OTHER)
        self.sb.v2_baseline(OLD)

        rc = self.sb.sync()

        self.assertNotEqual(0, rc)
        self.assertEqual(NEW, self.sb.windows_key())
        self.assertEqual(OTHER, self.sb.ubuntu_key())
        self.assertIsNone(self.sb.state()["devices"][SID]["baseline"])
        self.assertEqual("needs_attention", self.sb.state()["devices"][SID]["outcome"])

    def test_v2_baseline_is_kept_when_corroborated_by_one_current_record(self):
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(OLD)
        self.sb.v2_baseline(OLD)

        rc = self.sb.sync()

        self.assertEqual(0, rc)
        self.assertEqual(NEW, self.sb.ubuntu_key())
        self.assertEqual(NEW, self.sb.state()["devices"][SID]["baseline"])

    def test_corrupt_state_is_quarantined_and_never_guesses_writes(self):
        for payload in ("{not-json", "[]", json.dumps({"version": 99}), json.dumps({SID: "BADKEY"})):
            with self.subTest(payload=payload):
                self.setUp()
                os.makedirs(self.sb.state_dir, mode=0o700, exist_ok=True)
                with open(os.path.join(self.sb.state_dir, "state.json"), "w") as f:
                    f.write(payload)
                self.sb.windows_hive({DEVICE: NEW})
                self.sb.ubuntu_record(OLD)

                rc = self.sb.sync()

                self.assertNotEqual(0, rc)
                self.assertEqual(OLD, self.sb.ubuntu_key())
                self.assertEqual(NEW, self.sb.windows_key())
                corrupt_files = [n for n in os.listdir(self.sb.state_dir) if n.startswith("state.json.corrupt-")]
                self.assertEqual(1, len(corrupt_files))
                qpath = os.path.join(self.sb.state_dir, corrupt_files[0])
                self.assertEqual(0o600, stat.S_IMODE(os.stat(qpath).st_mode))
                with open(qpath) as f:
                    self.assertEqual(payload, f.read())

    def test_status_and_dry_run_do_not_quarantine_corrupt_state_on_disk(self):
        os.makedirs(self.sb.state_dir, mode=0o700, exist_ok=True)
        with open(os.path.join(self.sb.state_dir, "state.json"), "w") as f:
            f.write("{corrupt")
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(OLD)
        before = self.sb.snapshot()

        for flag in ("--status", "--dry-run"):
            with self.subTest(flag=flag):
                rc = self.sb.sync(flag)
                self.assertEqual(0, rc)
                self.assertNothingChanged(before)


@needs_reged
class DecisionRulesAndPendingRecovery(EngineTestCase):
    def test_ambiguous_divergence_from_baseline_reports_needs_attention_with_no_writes(self):
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(OTHER)
        self.sb.baseline(OLD, boot_id="boot-1")
        self.sb.boot_id = "boot-2"

        rc = self.sb.sync()

        self.assertNotEqual(0, rc)
        self.assertEqual(NEW, self.sb.windows_key())
        self.assertEqual(OTHER, self.sb.ubuntu_key())
        self.assertEqual([], self.sb.backups())
        self.assertEqual([], self.sb.bluez_actions)
        self.assertEqual("needs_attention", self.sb.state()["devices"][SID]["outcome"])

    def test_equal_keys_clear_satisfied_pending_without_os_writes(self):
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(NEW)
        self.sb.baseline(OLD, boot_id="boot-1")
        self.sb.volume_writable = False
        self.sb.sync()  # creates pending push NEW -> OLD

        # Windows now holds NEW too (e.g. user paired/updated externally)
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.volume_writable = True
        hive_before, info_before = read_bytes(self.sb.hive), self.sb.ubuntu_info()

        rc = self.sb.sync()

        self.assertEqual(0, rc)
        self.assertEqual(hive_before, read_bytes(self.sb.hive))
        self.assertEqual(info_before, self.sb.ubuntu_info())
        self.assertEqual([], self.sb.bluez_actions)
        self.assertIsNone(self.sb.state()["devices"][SID]["pending"])
        self.assertEqual(NEW, self.sb.state()["devices"][SID]["baseline"])

    def test_failed_export_survives_ubuntu_to_ubuntu_reboot_and_shutdown_without_pulling_stale_windows(self):
        # Boot 1: agree on OLD
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(OLD)
        self.assertEqual(0, self.sb.sync("--no-restart"))

        # User re-pairs in Ubuntu -> NEW; export fails because Windows is unwritable
        self.sb.ubuntu_record(NEW)
        self.sb.volume_writable = False
        self.sb.clock += 10
        self.assertEqual(0, self.sb.sync("--no-restart"))
        self.assertEqual(NEW, self.sb.ubuntu_key())
        self.assertEqual(OLD, self.sb.windows_key())
        self.assertEqual("push", self.sb.state()["devices"][SID]["pending"]["direction"])

        # Direct Ubuntu reboot (boot-2): Windows still has OLD, still unwritable at boot
        self.sb.boot_id = "boot-2"
        self.sb.clock += 10
        self.assertEqual(0, self.sb.sync("--no-restart"))
        self.assertEqual(NEW, self.sb.ubuntu_key())
        self.assertEqual(OLD, self.sb.windows_key())
        # Session snapshot in boot-2 matches NEW, yet pending push must NOT reverse!
        self.assertEqual(NEW, self.sb.state()["session_snapshot"][SID]["ubuntu_key"])
        self.assertEqual("push", self.sb.state()["devices"][SID]["pending"]["direction"])

        # Shutdown in boot-2 while Windows is still unwritable: must NEVER pull OLD
        self.sb.clock += 10
        self.assertEqual(0, self.sb.sync("--no-restart"))
        self.assertEqual(NEW, self.sb.ubuntu_key())
        self.assertEqual(OLD, self.sb.windows_key())

        # Later run when Windows is writable: retries and pushes NEW to Windows
        self.sb.volume_writable = True
        self.sb.clock += 10
        self.assertEqual(0, self.sb.sync("--no-restart"))
        self.assertEqual(NEW, self.sb.windows_key())
        self.assertEqual(NEW, self.sb.ubuntu_key())
        self.assertIsNone(self.sb.state()["devices"][SID]["pending"])
        self.assertEqual(NEW, self.sb.state()["devices"][SID]["baseline"])

    def test_failed_pull_retries_when_windows_source_and_ubuntu_target_stay_unchanged(self):
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD, boot_id="boot-1")

        # Make device directory read-only so writing Ubuntu fails
        dev_dir = os.path.join(self.sb.bt_dir, ADAPTER, DEVICE)
        os.chmod(dev_dir, 0o555)
        self.addCleanup(os.chmod, dev_dir, 0o700)

        self.sb.sync()
        self.assertEqual(OLD, self.sb.ubuntu_key())
        self.assertEqual("pull", self.sb.state()["devices"][SID]["pending"]["direction"])

        # Restore permissions and retry
        os.chmod(dev_dir, 0o700)
        rc = self.sb.sync()
        self.assertEqual(0, rc)
        self.assertEqual(NEW, self.sb.ubuntu_key())
        self.assertIsNone(self.sb.state()["devices"][SID]["pending"])
        self.assertEqual(NEW, self.sb.state()["devices"][SID]["baseline"])

    def test_changed_pending_source_invalidates_stale_plan_and_replans_fresh(self):
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(NEW)
        self.sb.baseline(OLD, boot_id="boot-1")
        self.sb.volume_writable = False
        self.sb.sync()  # pending push NEW -> OLD

        # User re-pairs in Ubuntu a second time to OTHER before retry
        self.sb.ubuntu_record(OTHER)
        self.sb.volume_writable = True
        rc = self.sb.sync()

        self.assertEqual(0, rc)
        self.assertEqual(OTHER, self.sb.windows_key())
        self.assertIsNone(self.sb.state()["devices"][SID]["pending"])
        self.assertEqual(OTHER, self.sb.state()["devices"][SID]["baseline"])

    def test_same_boot_restart_never_overwrites_boot_snapshot(self):
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(NEW)
        self.sb.sync()  # initial disagreement -> snapshot records NEW/OLD

        # Re-pair in Ubuntu -> OTHER, fail push (unwritable), then restart in same boot
        self.sb.ubuntu_record(OTHER)
        self.sb.volume_writable = False
        self.sb.sync()
        self.assertEqual(NEW, self.sb.state()["session_snapshot"][SID]["boot_ubuntu_key"])
        self.assertEqual("push", self.sb.state()["devices"][SID]["pending"]["direction"])

        # Worker restart in same boot: snapshot stays NEW, pending push succeeds when writable
        self.sb.volume_writable = True
        rc = self.sb.sync()
        self.assertEqual(0, rc)
        self.assertEqual(OTHER, self.sb.windows_key())
        self.assertEqual(NEW, self.sb.state()["session_snapshot"][SID]["boot_ubuntu_key"])

    def test_import_updates_expected_ubuntu_state_in_same_boot(self):
        # Boot run with Windows unavailable records snapshot OLD
        self.sb.boot_id = "boot-1"
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD)
        self.sb.windows_present = False
        with self.assertRaises(SystemExit):
            self.sb.sync()

        # Windows becomes available later in boot-1 with NEW -> import updates expected Ubuntu state
        self.sb.windows_present = True
        self.sb.windows_hive({DEVICE: NEW})
        self.assertEqual(0, self.sb.sync())
        self.assertEqual(NEW, self.sb.ubuntu_key())
        self.assertEqual(NEW, self.sb.state()["session_snapshot"][SID]["expected_ubuntu_key"])

        # Subsequent run in same boot stays in sync without misclassifying the import
        self.assertEqual(0, self.sb.sync("--no-restart"))
        self.assertEqual("in_sync", self.sb.state()["devices"][SID]["outcome"])

    def test_current_boot_ubuntu_change_plans_push_without_baseline_when_windows_matches_session(self):
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(NEW)
        self.sb.sync()  # needs_attention, records validated windows_key=OLD and expected_ubuntu_key=NEW

        # User re-pairs in Ubuntu during same boot -> OTHER
        self.sb.ubuntu_record(OTHER)
        rc = self.sb.sync()

        self.assertEqual(0, rc)
        self.assertEqual(OTHER, self.sb.windows_key())
        self.assertEqual(OTHER, self.sb.state()["devices"][SID]["baseline"])

    def test_prior_session_pending_export_permits_boot_pull_on_new_windows_key_and_retains_superseded(self):
        self.sb.installation_id = "win-vol-1"
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(OLD)
        self.assertEqual(0, self.sb.sync("--no-restart"))

        # Pair in Ubuntu -> NEW, export fails -> pending push created in boot-1
        self.sb.ubuntu_record(NEW)
        self.sb.volume_writable = False
        self.assertEqual(0, self.sb.sync("--no-restart"))
        self.assertEqual("push", self.sb.state()["devices"][SID]["pending"]["direction"])

        # User switches to Windows and pairs -> OTHER, then boots Ubuntu (boot-2)
        self.sb.windows_hive({DEVICE: OTHER})
        self.sb.volume_writable = True
        self.sb.boot_id = "boot-2"
        rc = self.sb.sync()

        self.assertEqual(0, rc)
        self.assertEqual(OTHER, self.sb.ubuntu_key())
        self.assertEqual(OTHER, self.sb.state()["devices"][SID]["baseline"])
        self.assertIsNone(self.sb.state()["devices"][SID]["pending"])
        sup = self.sb.state()["devices"][SID]["superseded_candidate"]
        self.assertEqual(NEW, sup["key"])
        self.assertEqual(OTHER, sup["superseded_by"])
        joined_log = "\n".join(self.sb.log)
        self.assertIn("superseded", joined_log)
        for secret in (OLD, NEW, OTHER):
            self.assertNotIn(secret, joined_log)

    def test_changed_pending_target_in_same_boot_does_not_auto_pull(self):
        self.sb.installation_id = "win-vol-1"
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(NEW)
        self.sb.baseline(OLD, boot_id="boot-1")
        self.sb.volume_writable = False
        self.sb.sync()  # pending push NEW -> OLD in boot-1

        # Windows externally changes to OTHER in same boot (not a boot-time switch)
        self.sb.windows_hive({DEVICE: OTHER})
        self.sb.volume_writable = True
        rc = self.sb.sync()

        self.assertNotEqual(0, rc)
        self.assertEqual(NEW, self.sb.ubuntu_key())
        self.assertEqual(OTHER, self.sb.windows_key())
        self.assertEqual("needs_attention", self.sb.state()["devices"][SID]["outcome"])


@needs_reged
class SafetyGuardsAndRecordValidation(EngineTestCase):
    def test_changed_installation_identity_blocks_prior_history_writes(self):
        self.sb.installation_id = "win-vol-1"
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(OLD)
        self.assertEqual(0, self.sb.sync())

        # Different Windows installation appears with NEW while Ubuntu has OLD
        self.sb.installation_id = "win-vol-2"
        self.sb.boot_id = "boot-2"
        self.sb.windows_hive({DEVICE: NEW})
        rc = self.sb.sync()

        self.assertNotEqual(0, rc)
        self.assertEqual(OLD, self.sb.ubuntu_key())
        self.assertEqual(NEW, self.sb.windows_key())
        self.assertEqual("needs_attention", self.sb.state()["devices"][SID]["outcome"])

    def test_incomplete_write_intent_blocks_affected_writes(self):
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD, boot_id="boot-1")
        st = self.sb.state()
        st["write_intent"] = {"status": "incomplete", "devices": [SID]}
        with open(os.path.join(self.sb.state_dir, "state.json"), "w") as f:
            json.dump(st, f)

        rc = self.sb.sync()

        self.assertNotEqual(0, rc)
        self.assertEqual(OLD, self.sb.ubuntu_key())
        self.assertEqual(NEW, self.sb.windows_key())
        self.assertEqual("blocked_intent", self.sb.state()["devices"][SID]["outcome"])

    def test_dirty_hive_blocks_pull_and_leaves_ubuntu_untouched(self):
        self.sb.windows_hive({DEVICE: NEW}, clean=False)
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD, boot_id="boot-1")

        self.sb.sync()

        self.assertEqual(OLD, self.sb.ubuntu_key())
        self.assertEqual([], self.sb.bluez_actions)
        self.assertEqual(OLD, self.sb.state()["devices"][SID]["baseline"])

    def test_removed_device_records_are_never_recreated_or_deleted(self):
        # Device removed in Ubuntu after prior agreement
        self.sb.windows_hive({DEVICE: OLD})
        os.makedirs(os.path.join(self.sb.bt_dir, ADAPTER), exist_ok=True)
        self.sb.baseline(OLD, boot_id="boot-1")
        self.sb.sync()
        self.assertIsNone(self.sb.ubuntu_key())
        self.assertEqual(OLD, self.sb.windows_key())

        # Device removed in Windows after prior agreement
        self.sb.windows_hive({})
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD, boot_id="boot-1")
        self.sb.sync()
        self.assertEqual(OLD, self.sb.ubuntu_key())
        self.assertIsNone(self.sb.windows_key())

    def test_invalid_ubuntu_and_windows_records_report_invalid_without_writing(self):
        # Invalid Ubuntu [LinkKey]
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record("NOT-HEX")
        self.sb.baseline(OLD, boot_id="boot-1")
        rc = self.sb.sync()
        self.assertNotEqual(0, rc)
        self.assertIn("NOT-HEX", self.sb.ubuntu_info())
        self.assertEqual(NEW, self.sb.windows_key())

        # Invalid Windows key value (4 bytes instead of 16)
        self.setUp()
        self.sb.windows_hive({DEVICE: "AABBCCDD"})
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD, boot_id="boot-1")
        rc = self.sb.sync()
        self.assertNotEqual(0, rc)
        self.assertEqual(OLD, self.sb.ubuntu_key())
        self.assertEqual("needs_attention", self.sb.state()["devices"][SID]["outcome"])

    def test_missing_select_current_never_falls_back_to_controlset001(self):
        with open(self.sb.hive, "wb") as f:
            f.write(build_hive(Key("ROOT")))
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD, boot_id="boot-1")

        rc = self.sb.sync()

        self.assertNotEqual(0, rc)
        self.assertEqual(OLD, self.sb.ubuntu_key())
        self.assertEqual("needs_attention", self.sb.state()["devices"][SID]["outcome"])

    def test_in_sync_device_does_not_clear_another_devices_pending_push(self):
        dev2 = "11:22:33:44:55:66"
        sid2 = f"{ADAPTER}/{dev2}"
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: OLD, dev2: OLD})
        self.sb.ubuntu_record(OLD, device=DEVICE)
        self.sb.ubuntu_record(NEW, device=dev2)
        self.sb.baseline(OLD, device=DEVICE, boot_id="boot-1")
        st = self.sb.state()
        st["devices"][sid2] = {"baseline": OLD, "pending": None}
        with open(os.path.join(self.sb.state_dir, "state.json"), "w") as f:
            json.dump(st, f)

        self.sb.volume_writable = False
        self.sb.sync()
        self.assertEqual("in_sync", self.sb.state()["devices"][SID]["outcome"])
        self.assertEqual("push", self.sb.state()["devices"][sid2]["pending"]["direction"])

        # Second sync while DEV1 agrees must keep DEV2's pending push intact
        self.sb.sync()
        self.assertEqual("push", self.sb.state()["devices"][sid2]["pending"]["direction"])

        # When writable, DEV2's pending push completes
        self.sb.volume_writable = True
        self.assertEqual(0, self.sb.sync())
        self.assertEqual(NEW, self.sb.windows_key(device=dev2))
        self.assertIsNone(self.sb.state()["devices"][sid2]["pending"])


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
