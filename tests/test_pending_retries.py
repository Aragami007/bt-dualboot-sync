"""Tests for Issue #12: pending-only one-shot retries with persisted backoff and cancellation."""
import json
import os
import subprocess
import unittest

from tests.support import ADAPTER, DEVICE, NEW, OLD, OTHER, EngineTestCase, load_tool, needs_reged, read_bytes

SID = f"{ADAPTER}/{DEVICE}"
DEVICE2 = "AA:BB:CC:DD:EE:02"
SID2 = f"{ADAPTER}/{DEVICE2}"


@needs_reged
class PendingRetryScheduleAndBackoffTests(EngineTestCase):
    def test_idle_status_and_dry_run_never_schedule_retries(self):
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD, boot_id="boot-1")

        self.assertEqual(0, self.sb.sync())
        self.assertEqual(0, self.sb.sync("--status"))
        self.assertEqual(0, self.sb.sync("--dry-run"))
        self.assertEqual([], self.sb.scheduled_retries)
        self.assertIsNone(self.sb.state().get("retry"))

        # Even when pending work exists, --status and --dry-run must NOT schedule or cancel retries.
        self.sb.ubuntu_record(NEW)
        self.sb.volume_writable = False
        self.sb.retry_events.clear()
        self.sb.scheduled_retries.clear()

        self.assertEqual(0, self.sb.sync("--status"))
        self.assertEqual(0, self.sb.sync("--dry-run"))
        self.assertEqual([], self.sb.retry_events)
        self.assertIsNone(self.sb.state().get("retry"))

    def test_transient_failure_schedules_full_backoff_progression_with_jitter_across_restarts(self):
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD, boot_id="boot-1")

        # Re-pair in Ubuntu while Windows is temporarily read-only.
        self.sb.ubuntu_record(NEW)
        self.sb.volume_writable = False
        self.sb.retry_jitter_fn = lambda: 0.25  # 25% of 60s max jitter = +15.0s at 600s cap

        # 1) Initial pairing-trigger fails transiently -> schedules 5s one-shot retry.
        self.sb.clock = 1_700_000_000
        self.assertEqual(0, self.sb.sync("--pairing-trigger"))
        st = self.sb.state()
        self.assertEqual("push", st["devices"][SID]["pending"]["direction"])
        self.assertEqual([5.0], self.sb.scheduled_retries)
        self.assertEqual(1, st["retry"]["attempt_count"])
        self.assertEqual(0, st["retry"]["backoff_index"])
        self.assertEqual(5.0, st["retry"]["delay_seconds"])
        self.assertEqual(1_700_000_005.0, st["retry"]["next_retry_at"])
        self.assertTrue(st["retry"]["scheduled"])
        self.assertTrue(st["retry"]["reason"])

        # 2) Simulate fresh process restart at t+5s -> --retry-pending schedules 30s.
        self.sb.clock = 1_700_000_005
        fresh_tool = load_tool()
        self.assertEqual(0, fresh_tool.main(["--retry-pending"], self.sb.env()))
        st = self.sb.state()
        self.assertEqual([5.0, 30.0], self.sb.scheduled_retries)
        self.assertEqual(2, st["retry"]["attempt_count"])
        self.assertEqual(1, st["retry"]["backoff_index"])
        self.assertEqual(30.0, st["retry"]["delay_seconds"])
        self.assertEqual(1_700_000_035.0, st["retry"]["next_retry_at"])

        # 3) Second retry at t+35s -> schedules 120s (2m).
        self.sb.clock = 1_700_000_035
        self.assertEqual(0, self.sb.sync("--retry-pending"))
        st = self.sb.state()
        self.assertEqual([5.0, 30.0, 120.0], self.sb.scheduled_retries)
        self.assertEqual(3, st["retry"]["attempt_count"])
        self.assertEqual(2, st["retry"]["backoff_index"])
        self.assertEqual(120.0, st["retry"]["delay_seconds"])
        self.assertEqual(1_700_000_155.0, st["retry"]["next_retry_at"])

        # 4) Third retry at t+155s -> capped at 600s + jitter (615.0s).
        self.sb.clock = 1_700_000_155
        self.assertEqual(0, self.sb.sync("--retry-pending"))
        st = self.sb.state()
        self.assertEqual([5.0, 30.0, 120.0, 615.0], self.sb.scheduled_retries)
        self.assertEqual(4, st["retry"]["attempt_count"])
        self.assertEqual(3, st["retry"]["backoff_index"])
        self.assertEqual(615.0, st["retry"]["delay_seconds"])
        self.assertEqual(1_700_000_770.0, st["retry"]["next_retry_at"])

        # 5) Subsequent retry stays capped at 600s + jitter (with new jitter sample).
        self.sb.retry_jitter_fn = lambda: 0.5  # +30.0s
        self.sb.clock = 1_700_000_770
        self.assertEqual(0, self.sb.sync("--retry-pending"))
        st = self.sb.state()
        self.assertEqual([5.0, 30.0, 120.0, 615.0, 630.0], self.sb.scheduled_retries)
        self.assertEqual(5, st["retry"]["attempt_count"])
        self.assertEqual(3, st["retry"]["backoff_index"])
        self.assertEqual(630.0, st["retry"]["delay_seconds"])

        # 6) Storage becomes writable -> --retry-pending completes export and cancels retry!
        self.sb.volume_writable = True
        self.sb.clock = 1_700_001_400
        self.assertEqual(0, self.sb.sync("--retry-pending"))
        self.assertEqual(NEW, self.sb.windows_key())
        st = self.sb.state()
        self.assertIsNone(st["devices"][SID]["pending"])
        self.assertIsNone(st["retry"])
        self.assertIsNone(self.sb.active_retry_delay)
        self.assertGreaterEqual(self.sb.retry_cancellations, 1)


@needs_reged
class RetryPendingRevalidationAndIdleTests(EngineTestCase):
    def test_retry_pending_uses_shared_lock_and_when_idle_cancels_lingering_retry_without_touching_os(self):
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD, boot_id="boot-1")
        st = self.sb.state()
        st["retry"] = {
            "attempt_count": 2,
            "backoff_index": 1,
            "delay_seconds": 30.0,
            "next_retry_at": 1_700_000_030.0,
            "scheduled_at": 1_700_000_000.0,
            "reason": "stale lingering retry",
            "scheduled": True,
            "boot_id": "boot-1",
            "pending_signature": [],
        }
        with open(os.path.join(self.sb.state_dir, "state.json"), "w", encoding="utf-8") as f:
            json.dump(st, f)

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
        rc = self.sb.sync("--retry-pending")

        self.assertEqual(0, rc)
        self.assertEqual(["enter", "exit"], lock_events)
        self.assertEqual([], self.sb.mounts)
        self.assertEqual([], self.sb.bluez_actions)
        self.assertEqual([], self.sb.scheduled_retries)
        self.assertEqual(1, self.sb.retry_cancellations)
        self.assertIsNone(self.sb.state()["retry"])

    def test_retry_pending_revalidates_changed_source_and_target_keys_without_stale_replay(self):
        # 1) Ubuntu key changes again before retry -> pushes the newest key (OTHER), not stale NEW.
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD, boot_id="boot-1")

        self.sb.ubuntu_record(NEW)
        self.sb.volume_writable = False
        self.assertEqual(0, self.sb.sync("--pairing-trigger"))
        self.assertEqual(NEW, self.sb.state()["devices"][SID]["pending"]["source_key"])
        self.assertEqual([5.0], self.sb.scheduled_retries)

        # User re-pairs Ubuntu a second time to OTHER, then Windows becomes writable.
        self.sb.ubuntu_record(OTHER)
        self.sb.volume_writable = True
        self.sb.clock += 5
        self.assertEqual(0, self.sb.sync("--retry-pending"))
        self.assertEqual(OTHER, self.sb.windows_key())
        self.assertEqual(OTHER, self.sb.state()["devices"][SID]["baseline"])
        self.assertIsNone(self.sb.state()["devices"][SID]["pending"])
        self.assertIsNone(self.sb.state()["retry"])
        self.assertIsNone(self.sb.active_retry_delay)

        # 2) Both sides diverge before retry -> ambiguous disagreement -> needs_attention, no writes, retry cancelled.
        self.sb.ubuntu_record(NEW)
        self.sb.volume_writable = False
        self.assertEqual(0, self.sb.sync("--pairing-trigger"))
        self.assertEqual("push", self.sb.state()["devices"][SID]["pending"]["direction"])
        self.assertIsNotNone(self.sb.state()["retry"])

        self.sb.windows_hive({DEVICE: OLD})
        hive_before = read_bytes(self.sb.hive)
        self.sb.volume_writable = True
        self.sb.clock += 5
        rc_att = self.sb.sync("--retry-pending")

        self.assertEqual(self.tool.EXIT_NEEDS_ATTENTION, rc_att)
        self.assertEqual(hive_before, read_bytes(self.sb.hive))
        self.assertEqual(NEW, self.sb.ubuntu_key())
        st = self.sb.state()
        self.assertEqual("needs_attention", st["devices"][SID]["outcome"])
        self.assertIsNone(st["devices"][SID]["pending"])
        self.assertIsNone(st["retry"])
        self.assertIsNone(self.sb.active_retry_delay)

    def test_retry_pending_cancels_when_keys_already_converged_or_record_removed(self):
        # 1) Windows key already matches Ubuntu key when retry runs -> in_sync & cancelled.
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(NEW)
        self.sb.baseline(OLD, boot_id="boot-1")
        self.sb.volume_writable = False
        self.assertEqual(0, self.sb.sync("--pairing-trigger"))
        self.assertIsNotNone(self.sb.state()["retry"])

        self.sb.windows_hive({DEVICE: NEW})
        hive_before = read_bytes(self.sb.hive)
        self.sb.volume_writable = True
        self.assertEqual(0, self.sb.sync("--retry-pending"))
        self.assertEqual(hive_before, read_bytes(self.sb.hive))
        self.assertEqual("in_sync", self.sb.state()["devices"][SID]["outcome"])
        self.assertIsNone(self.sb.state()["retry"])
        self.assertIsNone(self.sb.active_retry_delay)

        # 2) Ubuntu record removed before retry -> missing & cancelled without Windows write.
        self.sb.ubuntu_record(OTHER)
        self.sb.volume_writable = False
        self.assertEqual(0, self.sb.sync("--pairing-trigger"))
        self.assertIsNotNone(self.sb.state()["retry"])

        os.remove(os.path.join(self.sb.bt_dir, ADAPTER, DEVICE, "info"))
        self.sb.volume_writable = True
        self.assertEqual(0, self.sb.sync("--retry-pending"))
        self.assertEqual(NEW, self.sb.windows_key())
        self.assertEqual("missing", self.sb.state()["devices"][SID]["outcome"])
        self.assertIsNone(self.sb.state()["devices"][SID]["pending"])
        self.assertIsNone(self.sb.state()["retry"])
        self.assertIsNone(self.sb.active_retry_delay)

    def test_retry_pending_revalidates_and_recovers_incomplete_write_intent(self):
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(NEW)
        self.sb.baseline(OLD, boot_id="boot-1")

        orig_save = self.tool.save_state

        class SimulatedCrash(RuntimeError):
            pass

        def crash_after_pending_write(e, state_obj):
            orig_save(e, state_obj)
            wi = state_obj.get("write_intent")
            if isinstance(wi, dict) and wi.get("status") == "pending_write":
                raise SimulatedCrash("power loss before patch")

        with unittest.mock.patch.object(self.tool, "save_state", crash_after_pending_write):
            with self.assertRaises(SimulatedCrash):
                self.sb.sync()

        st_crashed = self.sb.state()
        self.assertEqual("pending_write", st_crashed["write_intent"]["status"])

        self.sb.clock += 5
        self.assertEqual(0, self.sb.sync("--retry-pending"))
        self.assertEqual(NEW, self.sb.windows_key())
        st_done = self.sb.state()
        self.assertIsNone(st_done["write_intent"])
        self.assertIsNone(st_done["retry"])
        self.assertIsNone(self.sb.active_retry_delay)

    def test_retry_pending_defers_pending_pull_while_bluez_active_and_completes_when_stopped(self):
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD, boot_id="boot-1")
        self.sb.bluez_running = True

        self.assertEqual(0, self.sb.sync("--pairing-trigger"))
        self.assertEqual(OLD, self.sb.ubuntu_key())
        self.assertEqual([], self.sb.bluez_actions)
        self.assertEqual("pull", self.sb.state()["devices"][SID]["pending"]["direction"])
        self.assertEqual([5.0], self.sb.scheduled_retries)

        self.sb.clock += 5
        self.assertEqual(0, self.sb.sync("--retry-pending"))
        self.assertEqual(OLD, self.sb.ubuntu_key())
        self.assertEqual([], self.sb.bluez_actions)
        self.assertEqual([5.0, 30.0], self.sb.scheduled_retries)

        self.sb.bluez_running = False
        self.sb.clock += 30
        self.assertEqual(0, self.sb.sync("--retry-pending"))
        self.assertEqual(NEW, self.sb.ubuntu_key())
        self.assertEqual([], self.sb.bluez_actions)
        self.assertIsNone(self.sb.state()["devices"][SID]["pending"])
        self.assertIsNone(self.sb.state()["retry"])
        self.assertIsNone(self.sb.active_retry_delay)


@needs_reged
class RetryCancellationPullOnlyAndPermanentTests(EngineTestCase):
    def test_pull_only_prevents_and_cancels_push_retries_without_prohibited_write_attempts(self):
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(NEW)
        self.sb.baseline(OLD, boot_id="boot-1")

        # 1) --pairing-trigger with --pull-only never schedules push retries.
        self.assertEqual(0, self.sb.sync("--pairing-trigger", "--pull-only"))
        self.assertEqual("push", self.sb.state()["devices"][SID]["pending"]["direction"])
        self.assertEqual([], self.sb.scheduled_retries)
        self.assertIsNone(self.sb.state()["retry"])

        # 2) Schedule a transient push retry when pull-only is disabled, then enable persistent pull-only.
        self.sb.volume_writable = False
        self.assertEqual(0, self.sb.sync("--pairing-trigger"))
        self.assertEqual([5.0], self.sb.scheduled_retries)
        self.assertIsNotNone(self.sb.state()["retry"])

        # --set-pull-only immediately cancels push-only retry.
        self.assertEqual(0, self.sb.sync("--set-pull-only"))
        self.assertIsNone(self.sb.state()["retry"])
        self.assertIsNone(self.sb.active_retry_delay)
        self.assertGreaterEqual(self.sb.retry_cancellations, 1)

        # Even if a retry record remained while persistent pull_only=true, --retry-pending
        # cancels it without attempting any Windows mount or write!
        st = self.sb.state()
        st["retry"] = {
            "attempt_count": 1,
            "backoff_index": 0,
            "delay_seconds": 5.0,
            "next_retry_at": 1_700_000_005.0,
            "scheduled_at": 1_700_000_000.0,
            "reason": "read-only",
            "scheduled": True,
            "boot_id": "boot-1",
            "pending_signature": [[SID, "push", NEW, OLD]],
        }
        with open(os.path.join(self.sb.state_dir, "state.json"), "w", encoding="utf-8") as f:
            json.dump(st, f)

        self.sb.mounts.clear()
        self.sb.volume_writable = True
        self.assertEqual(0, self.sb.sync("--retry-pending"))
        self.assertEqual([], self.sb.mounts)
        self.assertEqual(OLD, self.sb.windows_key())
        self.assertIsNone(self.sb.state()["retry"])
        self.assertIsNone(self.sb.active_retry_delay)

    def test_pull_only_still_allows_pending_pull_retries(self):
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD, boot_id="boot-1")
        self.sb.bluez_running = True
        self.assertEqual(0, self.sb.sync("--set-pull-only"))

        self.assertEqual(0, self.sb.sync("--pairing-trigger"))
        self.assertEqual("pull", self.sb.state()["devices"][SID]["pending"]["direction"])
        self.assertEqual([5.0], self.sb.scheduled_retries)

        self.sb.bluez_running = False
        self.assertEqual(0, self.sb.sync("--retry-pending"))
        self.assertEqual(NEW, self.sb.ubuntu_key())
        self.assertIsNone(self.sb.state()["retry"])
        self.assertIsNone(self.sb.active_retry_delay)

    def test_bitlocker_installation_change_and_ambiguous_volumes_cancel_without_retrying(self):
        # 1) BitLocker volume is unsupported/permanent -> no retry scheduled.
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(NEW)
        self.sb.baseline(OLD, boot_id="boot-1")
        self.sb.volumes = [{"device": "/dev/nvme0n1p3", "fstype": "bitlocker", "encrypted": True}]

        rc_bl = self.sb.sync("--pairing-trigger")
        self.assertEqual(self.tool.EXIT_ERROR, rc_bl)
        self.assertEqual([], self.sb.scheduled_retries)
        self.assertIsNone(self.sb.state()["retry"])

        # 2) Schedule retry on writable=False, then simulate installation_changed -> cancels retry.
        self.sb.volumes = None
        self.sb.volume_writable = False
        self.assertEqual(0, self.sb.sync("--pairing-trigger"))
        self.assertEqual([5.0], self.sb.scheduled_retries)
        self.assertIsNotNone(self.sb.state()["retry"])

        self.sb.installation_id = "other-windows-install"
        self.sb.volume_writable = True
        rc_inst = self.sb.sync("--retry-pending")
        self.assertEqual(self.tool.EXIT_NEEDS_ATTENTION, rc_inst)
        self.assertIsNone(self.sb.state()["retry"])
        self.assertIsNone(self.sb.active_retry_delay)

        # 3) Ambiguous multiple Windows volumes -> needs_attention, cancels retry.
        self.sb.installation_id = "sandbox-win-1"
        self.sb.volume_writable = False
        self.assertEqual(0, self.sb.sync("--pairing-trigger"))
        self.assertIsNotNone(self.sb.state()["retry"])
        self.sb.volumes = [
            {"device": "/dev/nvme0n1p3", "fstype": "ntfs", "uuid": "W1", "has_windows": True},
            {"device": "/dev/nvme0n1p4", "fstype": "ntfs", "uuid": "W2", "has_windows": True},
        ]
        rc_ambig = self.sb.sync("--retry-pending")
        self.assertEqual(self.tool.EXIT_NEEDS_ATTENTION, rc_ambig)
        self.assertIsNone(self.sb.state()["retry"])
        self.assertIsNone(self.sb.active_retry_delay)

    def test_ble_only_and_missing_devices_never_schedule_retries(self):
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({})
        self.sb.ubuntu_record(NEW, device=DEVICE)
        d2 = os.path.join(self.sb.bt_dir, ADAPTER, DEVICE2)
        os.makedirs(d2, exist_ok=True)
        with open(os.path.join(d2, "info"), "w", encoding="utf-8") as f:
            f.write("[General]\nName=BLE Only\n\n[LongTermKey]\nKey=" + NEW + "\n")

        self.assertEqual(0, self.sb.sync("--pairing-trigger"))
        self.assertEqual([], self.sb.scheduled_retries)
        self.assertIsNone(self.sb.state()["retry"])

    def test_choose_confirm_resolving_pending_device_cancels_active_retry(self):
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(NEW)
        self.sb.baseline(OLD, boot_id="boot-1")
        self.sb.volume_writable = False
        self.assertEqual(0, self.sb.sync("--pairing-trigger"))
        self.assertIsNotNone(self.sb.state()["retry"])

        self.sb.volume_writable = True
        rc = self.sb.sync("--choose", DEVICE, "--source", "ubuntu", "--confirm")
        self.assertEqual(0, rc)
        self.assertEqual(NEW, self.sb.windows_key())
        self.assertIsNone(self.sb.state()["retry"])
        self.assertIsNone(self.sb.active_retry_delay)


@needs_reged
class UnavailableStorageRebootAndConcurrencyTests(EngineTestCase):
    def test_unavailable_storage_and_reboot_persistence_with_status_and_triggers(self):
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(OLD)
        self.sb.bluez_running = False
        self.assertEqual(0, self.sb.sync("--boot"))

        self.sb.bluez_running = True
        self.sb.ubuntu_record(NEW)
        self.sb.windows_present = False
        rc1 = self.sb.sync("--pairing-trigger")
        self.assertEqual(self.tool.EXIT_ERROR, rc1)
        self.assertEqual([5.0], self.sb.scheduled_retries)
        self.assertEqual(1, self.sb.state()["retry"]["attempt_count"])

        # --status reports scheduled retry (when Windows readable) without modifying state or scheduler.
        self.sb.windows_present = True
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.volume_writable = False
        self.sb.log.clear()
        ev_before = list(self.sb.retry_events)
        self.assertEqual(0, self.sb.sync("--status"))
        self.assertIn("Pending retry: attempt 1", "\n".join(self.sb.log))
        self.assertEqual(ev_before, self.sb.retry_events)
        self.sb.windows_present = False
        self.sb.volume_writable = True

        # --retry-pending while Windows is still unavailable advances backoff to 30s.
        self.sb.clock += 5
        rc2 = self.sb.sync("--retry-pending")
        self.assertEqual(self.tool.EXIT_ERROR, rc2)
        self.assertEqual([5.0, 30.0], self.sb.scheduled_retries)
        self.assertEqual(2, self.sb.state()["retry"]["attempt_count"])

        # Direct Ubuntu reboot (boot-2) while Windows is still unavailable:
        # pending push and retry state persist across reboot, and --boot schedules next retry in new boot!
        self.sb.boot_id = "boot-2"
        self.sb.bluez_running = False
        self.sb.clock += 30
        with self.assertRaises(SystemExit):
            self.sb.sync("--boot")
        st_boot2 = self.sb.state()
        self.assertEqual("boot-2", st_boot2["boot_id"])
        self.assertEqual("push", st_boot2["devices"][SID]["pending"]["direction"])
        self.assertEqual(3, st_boot2["retry"]["attempt_count"])
        self.assertEqual("boot-2", st_boot2["retry"]["boot_id"])
        self.assertEqual([5.0, 30.0, 120.0], self.sb.scheduled_retries)

        # Windows becomes available on --shutdown -> completes export and cancels retry!
        self.sb.windows_present = True
        self.sb.windows_hive({DEVICE: OLD})
        self.assertEqual(0, self.sb.sync("--shutdown"))
        self.assertEqual(NEW, self.sb.windows_key())
        self.assertIsNone(self.sb.state()["devices"][SID]["pending"])
        self.assertIsNone(self.sb.state()["retry"])
        self.assertIsNone(self.sb.active_retry_delay)

    def test_superseding_pairing_trigger_resets_backoff_and_replaces_without_duplicate_timers(self):
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD, boot_id="boot-1")
        self.sb.volume_writable = False

        self.sb.ubuntu_record(NEW)
        self.assertEqual(0, self.sb.sync("--pairing-trigger"))
        self.sb.clock += 5
        self.assertEqual(0, self.sb.sync("--retry-pending"))
        self.assertEqual([5.0, 30.0], self.sb.scheduled_retries)
        self.assertEqual(1, self.sb.state()["retry"]["backoff_index"])

        # User re-pairs again to OTHER while 30s timer is pending -> replaces with fresh 5s retry.
        self.sb.ubuntu_record(OTHER)
        self.sb.clock += 2
        self.assertEqual(0, self.sb.sync("--pairing-trigger"))
        st = self.sb.state()
        self.assertEqual(0, st["retry"]["backoff_index"])
        self.assertEqual(1, st["retry"]["attempt_count"])
        self.assertEqual(5.0, st["retry"]["delay_seconds"])
        self.assertEqual([5.0, 30.0, 5.0], self.sb.scheduled_retries)

        # Complete on --boot -> cancels retry.
        self.sb.boot_id = "boot-2"
        self.sb.bluez_running = False
        self.sb.volume_writable = True
        self.assertEqual(0, self.sb.sync("--boot"))
        self.assertEqual(OTHER, self.sb.windows_key())
        self.assertIsNone(self.sb.state()["retry"])
        self.assertIsNone(self.sb.active_retry_delay)

    def test_busy_lock_on_pairing_trigger_and_watcher_is_never_silently_lost(self):
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD, boot_id="boot-1")

        src = self.tool.ScriptedEventSource(
            advance_clock=lambda dt: setattr(self.sb, "clock", self.sb.clock + dt)
        )
        dev_dir = os.path.join(self.sb.bt_dir, ADAPTER, DEVICE)
        os.makedirs(self.sb.state_dir, mode=0o700, exist_ok=True)
        holder_ctx = self.tool.exclusive_sync_lock(self.sb.state_dir, timeout=0.0)
        holder_ctx.__enter__()
        try:
            self.sb.lock_timeout = 0.0
            src.schedule(0.0, lambda: self.sb.ubuntu_record(NEW), [
                self.tool.WatchEvent(kind="fs", path=dev_dir, name="info", mask=self.tool.IN_MOVED_TO)
            ])
            watcher = self.tool.PairingWatcher(
                self.sb.env(), event_source=src, settle_seconds=0.1, max_partial_retries=1
            )
            rc = watcher.run()
            self.assertEqual(0, rc)
            self.assertEqual(1, watcher.sync_runs)
            self.assertEqual(OLD, watcher.tracked_keys[SID])
            self.assertEqual([5.0], self.sb.scheduled_retries)

            # Even if --retry-pending collides with the held lock, it keeps scheduling (not dropped).
            self.sb.clock += 5
            self.assertEqual(self.tool.EXIT_BUSY, self.sb.sync("--retry-pending"))
            self.assertEqual([5.0, 5.0], self.sb.scheduled_retries)
        finally:
            holder_ctx.__exit__(None, None, None)

        # Lock released -> --retry-pending runs, exports NEW, and cancels retry!
        self.sb.clock += 5
        self.assertEqual(0, self.sb.sync("--retry-pending"))
        self.assertEqual(NEW, self.sb.windows_key())
        self.assertIsNone(self.sb.state()["retry"])
        self.assertIsNone(self.sb.active_retry_delay)

    def test_retry_pending_honors_uninstall_skip_stop_and_near_deadline_budget(self):
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(NEW)
        self.sb.baseline(OLD, boot_id="boot-1")

        env = self.sb.env()
        orig_run = env.run

        def slow_run(cmd, **kw):
            if cmd[0] == "reged":
                self.sb.clock += 4.5
            return orig_run(cmd, **kw)

        env.run = slow_run
        rc = self.tool.main(["--pairing-trigger", "--budget-seconds", "10"], env)
        self.assertEqual(0, rc)
        self.assertEqual(OLD, self.sb.windows_key())
        self.assertEqual([5.0], self.sb.scheduled_retries)

        with open(os.path.join(self.sb.state_dir, "uninstall-skip-stop"), "w", encoding="utf-8") as f:
            f.write("1\n")
        self.sb.mounts.clear()
        rc_skip = self.sb.sync("--retry-pending")
        self.assertEqual(0, rc_skip)
        self.assertEqual([], self.sb.mounts)
        self.assertIsNone(self.sb.active_retry_delay)
        self.assertGreaterEqual(self.sb.retry_cancellations, 1)


class SystemdRetrySchedulerUnitTests(unittest.TestCase):
    def test_scheduler_replaces_existing_timer_and_uses_non_overlapping_systemd_run(self):
        tool = load_tool()
        calls = []

        def spy_run(cmd, **kw):
            calls.append((list(cmd), kw.get("timeout")))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        sched = tool.SystemdRetryScheduler(
            run_fn=spy_run,
            exec_path="/usr/local/sbin/bt-dualboot-sync",
        )
        ok = sched.schedule(615.0)
        self.assertTrue(ok)
        self.assertEqual(
            [
                ["systemctl", "stop", "bt-dualboot-sync-retry.timer"],
                ["systemctl", "reset-failed", "bt-dualboot-sync-retry.timer", "bt-dualboot-sync-retry.service"],
                ["systemctl", "stop", "bt-dualboot-sync-retry-next.timer"],
                ["systemctl", "reset-failed", "bt-dualboot-sync-retry-next.timer", "bt-dualboot-sync-retry-next.service"],
                [
                    "systemd-run",
                    "--on-active=615s",
                    "--unit=bt-dualboot-sync-retry",
                    "--collect",
                    "--quiet",
                    "--description=bt-dualboot-sync pending retry",
                    "-p",
                    "SuccessExitStatus=0 1 2 3",
                    "/usr/local/sbin/bt-dualboot-sync",
                    "--retry-pending",
                ],
            ],
            [c[0] for c in calls],
        )

        calls.clear()

        def self_active_run(cmd, **kw):
            calls.append(list(cmd))
            if cmd[0] == "systemd-run" and "--unit=bt-dualboot-sync-retry" in cmd:
                return subprocess.CompletedProcess(cmd, 1, "", "Unit bt-dualboot-sync-retry.service already exists.")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        sched2 = tool.SystemdRetryScheduler(
            run_fn=self_active_run,
            exec_path="/usr/local/sbin/bt-dualboot-sync",
        )
        self.assertTrue(sched2.schedule(30.0))
        systemd_runs = [c for c in calls if c[0] == "systemd-run"]
        self.assertEqual(2, len(systemd_runs))
        self.assertIn("--unit=bt-dualboot-sync-retry-next", systemd_runs[1])
        self.assertIn("--on-active=30s", systemd_runs[1])


if __name__ == "__main__":
    unittest.main()
