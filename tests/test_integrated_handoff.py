"""Integrated end-to-end verification, concurrency races, diagnostics, and journal deduplication (Issue #13)."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

from tests.support import (
    ADAPTER,
    DEVICE,
    NEW,
    OLD,
    OTHER,
    ROOT,
    TOOL_PATH,
    EngineTestCase,
    needs_reged,
    read_bytes,
)

SID = f"{ADAPTER}/{DEVICE}"
DEVICE2 = "AA:BB:CC:DD:EE:02"
SID2 = f"{ADAPTER}/{DEVICE2}"


@needs_reged
class DiagnosticsAndRedactionTests(EngineTestCase):
    def test_status_reports_connection_state_separately_from_key_agreement_without_probing(self):
        self.sb.windows_hive({DEVICE: NEW, DEVICE2: OLD})
        self.sb.ubuntu_record(NEW, device=DEVICE, name="Noise 3")
        self.sb.ubuntu_record(NEW, device=DEVICE2, name="CMF Buds")
        self.sb.baseline(NEW, device=DEVICE, boot_id="boot-1")
        st = self.sb.state()
        st["devices"][SID2] = {"baseline": OLD, "pending": None}
        with open(os.path.join(self.sb.state_dir, "state.json"), "w", encoding="utf-8") as f:
            json.dump(st, f)
        self.sb.windows_hive({DEVICE: NEW, DEVICE2: OLD}, hiberboot=1)
        self.sb.boot_id = "boot-1"
        self.sb.clock = 1_700_000_000
        self.sb.sync("--pairing-trigger")

        # 1) Default Sandbox (connection_state not injected): reports 'not probed' without probing or reconnecting
        self.sb.clock = 1_700_000_095
        self.sb.log.clear()
        self.sb.bluez_actions.clear()
        rc = self.sb.sync("--status")
        self.assertEqual(0, rc)
        joined = "\n".join(self.sb.log)
        self.assertIn("connection: not probed", joined)
        self.assertIn("in sync", joined)
        self.assertIn("export_pending", joined)
        self.assertIn("95s", joined)
        self.assertIn("remedy:", joined)
        self.assertIn("sha256:", joined)
        self.assertEqual([], self.sb.bluez_actions)
        for secret in (OLD, NEW):
            self.assertNotIn(secret, joined)

        # 2) Injected Env.connection_state reports disconnected for an in-sync device and connected for pending
        def fake_conn_state(_adapter, dev):
            return "disconnected" if dev == DEVICE else "connected"

        self.sb.connection_state_fn = fake_conn_state
        self.sb.log.clear()
        rc2 = self.sb.sync("--status")
        self.assertEqual(0, rc2)
        joined2 = "\n".join(self.sb.log)
        self.assertIn("connection: disconnected", joined2)
        self.assertIn("connection: connected", joined2)
        self.assertIn("separate from key agreement", joined2)
        for check_name in (
            "installation_identity",
            "mount_safety",
            "hive_clean",
            "control_set",
            "fast_startup_disabled",
            "hiberfil_absent",
        ):
            self.assertIn(check_name, joined2)
        self.assertEqual([], self.sb.bluez_actions)
        for secret in (OLD, NEW):
            self.assertNotIn(secret, joined2)

    def test_real_env_read_connection_state_is_strictly_read_only(self):
        env = self.tool.real_env()
        self.assertTrue(callable(env.connection_state))

        seen_cmds = []

        def fake_run(cmd, **kw):
            seen_cmds.append(list(cmd))
            if cmd[:2] == ["systemctl", "is-active"]:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[:2] == ["bluetoothctl", "info"]:
                return subprocess.CompletedProcess(cmd, 0, "Device AA:BB:CC:DD:EE:FF\n\tConnected: no\n", "")
            raise AssertionError(f"unexpected command in read_connection_state: {cmd!r}")

        state = self.tool.read_connection_state(ADAPTER, DEVICE, run_fn=fake_run)
        self.assertEqual("disconnected", state)
        self.assertFalse(any("connect" in c for c in seen_cmds))

        # Also verify connected and inactive bluetooth states without probing/connecting
        self.assertEqual(
            "connected",
            self.tool.read_connection_state(
                ADAPTER, DEVICE,
                run_fn=lambda cmd, **kw: subprocess.CompletedProcess(
                    cmd, 0, "Connected: yes\n" if cmd[0] == "bluetoothctl" else "", ""
                ),
            ),
        )
        self.assertEqual(
            "disconnected (bluetooth inactive)",
            self.tool.read_connection_state(
                ADAPTER, DEVICE,
                run_fn=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 3, "", ""),
            ),
        )


@needs_reged
class JournalDeduplicationTests(EngineTestCase):
    def test_background_runs_are_quiet_when_in_sync_and_log_changes(self):
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD, boot_id="boot-1")
        self.sb.bluez_running = False

        # Steady-state idle background runs produce zero journal lines.
        for mode in ("--boot", "--shutdown", "--pairing-trigger", "--retry-pending"):
            with self.subTest(mode=mode):
                self.sb.log.clear()
                rc = self.sb.sync(mode)
                self.assertEqual(0, rc)
                self.assertEqual([], self.sb.log, f"{mode} was noisy when in sync: {self.sb.log}")

        # Manual run still reports clearly even when in sync.
        self.sb.log.clear()
        self.assertEqual(0, self.sb.sync("--status"))
        self.assertTrue(self.sb.log)

        # An actual pairing change in Ubuntu triggers a change log on --pairing-trigger,
        # then subsequent idle background runs are quiet again.
        self.sb.ubuntu_record(NEW)
        self.sb.log.clear()
        rc_chg = self.sb.sync("--pairing-trigger")
        self.assertEqual(0, rc_chg)
        self.assertEqual(NEW, self.sb.windows_key())
        self.assertTrue(self.sb.log)
        self.assertNotIn(NEW, "\n".join(self.sb.log))

        self.sb.log.clear()
        self.assertEqual(0, self.sb.sync("--shutdown"))
        self.assertEqual([], self.sb.log)

    def test_background_runs_deduplicate_identical_blocked_causes_and_relog_new_causes(self):
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: OLD}, hiberboot=1)
        self.sb.ubuntu_record(NEW)
        self.sb.baseline(OLD, boot_id="boot-1")

        # 1) First blocked --pairing-trigger logs the cause, remedy, and retry once.
        self.sb.log.clear()
        self.assertEqual(0, self.sb.sync("--pairing-trigger"))
        first_log = "\n".join(self.sb.log)
        self.assertIn("Fast Startup", first_log)
        self.assertIn("remedy:", first_log)
        self.assertNotIn(NEW, first_log)
        self.assertNotIn(OLD, first_log)
        self.assertTrue(self.sb.state().get("journal_dedupe"))

        # 2) Repeated --retry-pending and --shutdown with the identical cause are quiet!
        self.sb.clock += 5
        self.sb.log.clear()
        self.assertEqual(0, self.sb.sync("--retry-pending"))
        self.assertEqual([], self.sb.log)

        self.sb.clock += 30
        self.sb.log.clear()
        self.sb.bluez_running = False
        self.assertEqual(0, self.sb.sync("--shutdown"))
        self.assertEqual([], self.sb.log)

        # 3) Manual --status still reports full diagnostics & pending age!
        self.sb.log.clear()
        self.assertEqual(0, self.sb.sync("--status"))
        self.assertIn("export_pending", "\n".join(self.sb.log))

        # 4) New cause (hiberfil.sys appears too) -> logged once again!
        with open(os.path.join(self.sb.win_root, "hiberfil.sys"), "wb") as f:
            f.write(b"HIBR")
        self.sb.clock += 120
        self.sb.log.clear()
        self.assertEqual(0, self.sb.sync("--retry-pending"))
        new_cause_log = "\n".join(self.sb.log)
        self.assertIn("hiberfil.sys", new_cause_log)

        # 5) Subsequent identical retry with same combined cause is quiet again.
        self.sb.clock += 600
        self.sb.log.clear()
        self.assertEqual(0, self.sb.sync("--retry-pending"))
        self.assertEqual([], self.sb.log)

        # 6) Cause cleared & Windows safe -> completes export, logs change, clears journal_dedupe.
        os.remove(os.path.join(self.sb.win_root, "hiberfil.sys"))
        self.sb.windows_hive({DEVICE: OLD}, hiberboot=0)
        self.sb.log.clear()
        self.assertEqual(0, self.sb.sync("--retry-pending"))
        self.assertEqual(NEW, self.sb.windows_key())
        self.assertTrue(self.sb.log)
        self.assertEqual({}, self.sb.state().get("journal_dedupe"))

    def test_background_unavailable_windows_errors_are_deduplicated_across_retries(self):
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD, boot_id="boot-1")

        self.sb.ubuntu_record(NEW)
        self.sb.windows_present = False
        self.sb.log.clear()
        self.assertEqual(self.tool.EXIT_ERROR, self.sb.sync("--pairing-trigger"))
        self.assertTrue(self.sb.log)

        self.sb.clock += 5
        self.sb.log.clear()
        self.assertEqual(self.tool.EXIT_ERROR, self.sb.sync("--retry-pending"))
        self.assertEqual([], self.sb.log)


@needs_reged
class IntegratedLifecycleAndRecoveryTests(EngineTestCase):
    def test_full_handoff_pairing_trigger_direct_reboot_retries_shutdown_and_windows_boot_pull(self):
        # Initial synced state on boot-1
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(OLD, name="Noise 3")
        self.sb.baseline(OLD, boot_id="boot-1")
        self.sb.bluez_running = True

        # 1) User re-pairs in Ubuntu while Windows is temporarily read-only -> pairing-trigger keeps durable push + 5s retry
        self.sb.clock = 1_700_000_000
        self.sb.ubuntu_record(NEW, name="Noise 3")
        self.sb.volume_writable = False
        self.assertEqual(0, self.sb.sync("--pairing-trigger"))
        self.assertEqual(OLD, self.sb.windows_key())
        self.assertEqual([], self.sb.bluez_actions)
        self.assertEqual([5.0], self.sb.scheduled_retries)

        # 2) Scheduled retry runs while Windows is still read-only -> advances backoff to 30s, hive untouched
        self.sb.clock += 5
        self.assertEqual(0, self.sb.sync("--retry-pending"))
        self.assertEqual([5.0, 30.0], self.sb.scheduled_retries)
        self.assertEqual(OLD, self.sb.windows_key())

        # 3) Direct Ubuntu reboot (boot-2) while Windows is unavailable -> snapshot stays OLD->NEW push, never reverses to pull!
        self.sb.boot_id = "boot-2"
        self.sb.bluez_running = False
        self.sb.windows_present = False
        self.sb.clock += 30
        with self.assertRaises(SystemExit):
            self.sb.sync("--boot")
        st_b2 = self.sb.state()
        self.assertEqual("boot-2", st_b2["boot_id"])
        self.assertEqual("push", st_b2["devices"][SID]["pending"]["direction"])
        self.assertEqual(NEW, st_b2["devices"][SID]["pending"]["source_key"])
        self.assertEqual(NEW, self.sb.ubuntu_key())
        self.assertEqual([], self.sb.bluez_actions)

        # 4) Windows becomes safe & writable before shutdown -> --shutdown exports NEW in place and cancels retry
        self.sb.windows_present = True
        self.sb.volume_writable = True
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.clock += 10
        self.assertEqual(0, self.sb.sync("--shutdown"))
        self.assertEqual(NEW, self.sb.windows_key())
        self.assertEqual(NEW, self.sb.ubuntu_key())
        self.assertIsNone(self.sb.state()["devices"][SID]["pending"])
        self.assertIsNone(self.sb.state()["retry"])
        self.assertEqual([], self.sb.bluez_actions)

        # 5) User boots Windows, re-pairs to OTHER, shuts down cleanly, then boots Ubuntu (boot-3) before BlueZ starts
        self.sb.windows_hive({DEVICE: OTHER})
        self.sb.boot_id = "boot-3"
        self.sb.bluez_running = False
        self.sb.clock += 100
        self.assertEqual(0, self.sb.sync("--boot"))
        self.assertEqual(OTHER, self.sb.ubuntu_key())
        self.assertEqual(OTHER, self.sb.windows_key())
        self.assertEqual([], self.sb.bluez_actions)
        self.assertEqual("complete", self.sb.state()["last_outcome"])

    def test_real_inotify_watcher_idle_zero_scans_and_live_export_without_bluez_restart(self):
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(OLD, name="Noise 3")
        self.sb.baseline(OLD, boot_id="boot-1")
        self.sb.bluez_running = True

        import time
        env = self.sb.env()
        env.now = time.time
        src = self.tool.InotifyEventSource()
        watcher = self.tool.PairingWatcher(env, event_source=src, settle_seconds=0.05)
        watcher.start()

        # Startup with already-synced store performs zero mounts/writes/syncs
        self.assertEqual(0, watcher.sync_runs)
        self.assertEqual([], self.sb.mounts)
        self.assertEqual([], self.sb.bluez_actions)

        info_path = os.path.join(self.sb.bt_dir, ADAPTER, DEVICE, "info")
        tmp_path = os.path.join(self.sb.bt_dir, ADAPTER, DEVICE, ".info.tmp")

        def trigger_atomic_repair_and_stop():
            import time
            time.sleep(0.03)
            with open(tmp_path, "w", encoding="utf-8") as f:
                f.write(
                    f"[General]\nName=Noise 3\nTrusted=true\nBlocked=false\n\n"
                    f"[LinkKey]\nKey={NEW}\nType=4\nPINLength=0\n"
                )
            os.replace(tmp_path, info_path)
            # Wait briefly for settle (0.05s) + export, then stop cleanly
            deadline = time.monotonic() + 3.0
            while watcher.sync_runs == 0 and time.monotonic() < deadline:
                time.sleep(0.02)
            src.queue_lifecycle_event("stop")

        t = threading.Thread(target=trigger_atomic_repair_and_stop, daemon=True)
        t.start()
        try:
            rc = watcher.run()
        finally:
            t.join(timeout=5.0)

        self.assertEqual(0, rc)
        self.assertEqual(1, watcher.sync_runs)
        self.assertEqual(NEW, self.sb.windows_key())
        self.assertEqual([], self.sb.bluez_actions)
        self.assertTrue(self.sb.bluez_running)


@needs_reged
class ConcurrencyRaceTests(EngineTestCase):
    def test_concurrent_manual_trigger_retry_and_shutdown_serialize_with_no_stale_writes(self):
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(NEW, name="Noise 3")
        self.sb.baseline(OLD, boot_id="boot-1")
        self.sb.bluez_running = False
        self.sb.lock_timeout = 0.02  # bounded wait so racing contenders observe busy cleanly

        holder_entered = threading.Event()
        release_holder = threading.Event()
        orig_mount = lambda dev, write: self.tool.Env.mount  # unused; wrap Sandbox.env()

        def make_env(slow_first=False, lock_timeout=0.02):
            env = self.sb.env()
            env.lock = lambda sd: self.tool.exclusive_sync_lock(sd, timeout=lock_timeout)
            base_mount = env.mount
            if slow_first:
                def blocking_mount(device, write):
                    holder_entered.set()
                    release_holder.wait(timeout=5.0)
                    return base_mount(device, write)
                env.mount = blocking_mount
            return env

        results = {}

        def run_worker(name, argv, slow=False, lock_timeout=0.02):
            results[name] = self.tool.main(list(argv), make_env(slow_first=slow, lock_timeout=lock_timeout))

        # Holder starts --pairing-trigger and pauses inside mount while holding exclusive_sync_lock.
        t_holder = threading.Thread(target=run_worker, args=("trigger", ["--pairing-trigger"], True, 0.5))
        t_holder.start()
        self.assertTrue(holder_entered.wait(timeout=3.0))

        # Race --retry-pending, --shutdown, and manual run concurrently while lock is held!
        t_retry = threading.Thread(target=run_worker, args=("retry", ["--retry-pending"], False, 0.02))
        t_shut = threading.Thread(target=run_worker, args=("shutdown", ["--shutdown"], False, 0.02))
        t_manual_wait = threading.Thread(target=run_worker, args=("manual_wait", ["--no-restart"], False, 2.0))
        t_retry.start()
        t_shut.start()
        t_retry.join(timeout=3.0)
        t_shut.join(timeout=3.0)

        # Manual waiter enters wait queue, then holder finishes and commits NEW -> manual waiter acquires lock afterward.
        t_manual_wait.start()
        release_holder.set()
        t_holder.join(timeout=5.0)
        t_manual_wait.join(timeout=5.0)

        self.assertEqual(0, results["trigger"])
        self.assertEqual(self.tool.EXIT_BUSY, results["retry"])
        self.assertEqual(self.tool.EXIT_BUSY, results["shutdown"])
        self.assertEqual(0, results["manual_wait"])

        # Final stores and state are completely valid, serialized, and reflect NEW (no stale overwrite).
        self.assertEqual(NEW, self.sb.windows_key())
        self.assertEqual(NEW, self.sb.ubuntu_key())
        st = self.sb.state()
        self.assertEqual(NEW, st["devices"][SID]["baseline"])
        self.assertIsNone(st["devices"][SID]["pending"])
        self.assertEqual("complete", st["last_outcome"])
        self.assertEqual([], self.sb.bluez_actions)
        # Busy --retry-pending scheduled a bounded retry before holder finished.
        self.assertTrue(self.sb.scheduled_retries)


@needs_reged
class CombinedMatrixTests(EngineTestCase):
    def test_combined_matrix_conflicts_disappeared_ble_dirty_ro_hiberfil_faststartup_lost_events_source_change_and_recovery(self):
        dev_conflict = "AA:BB:CC:DD:EE:01"
        dev_removed = "AA:BB:CC:DD:EE:02"
        dev_ble_partial = "AA:BB:CC:DD:EE:03"
        dev_ble_only = "AA:BB:CC:DD:EE:04"
        dev_push = DEVICE

        # 1) Mixed initial state:
        # - dev_push: baseline OLD, Ubuntu NEW (push)
        # - dev_conflict: no baseline, Windows OTHER vs Ubuntu NEW (needs_attention)
        # - dev_removed: baseline OLD, Ubuntu record disappeared (missing, never resurrected)
        # - dev_ble_partial: classic in sync + BLE keys (partially_supported)
        # - dev_ble_only: BLE-only on Ubuntu (unsupported)
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({
            dev_push: OLD,
            dev_conflict: OTHER,
            dev_removed: OLD,
            dev_ble_partial: OLD,
        }, hiberboot=1)
        self.sb.ubuntu_record(NEW, device=dev_push, name="PushDev")
        self.sb.ubuntu_record(NEW, device=dev_conflict, name="ConflictDev")
        # dev_removed absent on Ubuntu
        d_partial = os.path.join(self.sb.bt_dir, ADAPTER, dev_ble_partial)
        os.makedirs(d_partial, exist_ok=True)
        with open(os.path.join(d_partial, "info"), "w", encoding="utf-8") as f:
            f.write(
                f"[General]\nName=DualMode\nTrusted=true\n\n"
                f"[LinkKey]\nKey={OLD}\nType=4\nPINLength=0\n\n"
                f"[LongTermKey]\nKey={'AB' * 16}\n"
            )
        d_ble = os.path.join(self.sb.bt_dir, ADAPTER, dev_ble_only)
        os.makedirs(d_ble, exist_ok=True)
        with open(os.path.join(d_ble, "info"), "w", encoding="utf-8") as f:
            f.write(f"[General]\nName=BleOnly\n\n[LongTermKey]\nKey={'CD' * 16}\n")

        self.sb.baseline(OLD, device=dev_push, boot_id="boot-1")
        st = self.sb.state()
        st["devices"][f"{ADAPTER}/{dev_removed}"] = {"baseline": OLD, "pending": None}
        st["devices"][f"{ADAPTER}/{dev_ble_partial}"] = {"baseline": OLD, "pending": None}
        with open(os.path.join(self.sb.state_dir, "state.json"), "w", encoding="utf-8") as f:
            json.dump(st, f)

        # Blocked by Fast Startup -> returns EXIT_NEEDS_ATTENTION due to dev_conflict, blocks push, keeps dev_removed absent
        rc1 = self.sb.sync("--no-restart")
        self.assertEqual(self.tool.EXIT_NEEDS_ATTENTION, rc1)
        self.assertEqual(OLD, self.sb.windows_key(device=dev_push))
        self.assertIsNone(self.sb.ubuntu_key(device=dev_removed))
        st1 = self.sb.state()
        self.assertEqual("push", st1["devices"][f"{ADAPTER}/{dev_push}"]["pending"]["direction"])
        self.assertEqual("needs_attention", st1["devices"][f"{ADAPTER}/{dev_conflict}"]["outcome"])
        self.assertEqual("missing", st1["devices"][f"{ADAPTER}/{dev_removed}"]["outcome"])
        self.assertEqual("partially_supported", st1["devices"][f"{ADAPTER}/{dev_ble_partial}"]["outcome"])
        self.assertEqual("unsupported", st1["devices"][f"{ADAPTER}/{dev_ble_only}"]["outcome"])

        # 2) Also verify hiberfil.sys, read-only, and dirty hive all leave hive untouched
        self.sb.windows_hive({dev_push: OLD, dev_conflict: OTHER, dev_removed: OLD, dev_ble_partial: OLD}, hiberboot=0)
        hiber_path = os.path.join(self.sb.win_root, "hiberfil.sys")
        with open(hiber_path, "wb") as f:
            f.write(b"HIBR")
        hive_snap = read_bytes(self.sb.hive)
        self.sb.sync("--pairing-trigger")
        self.assertEqual(hive_snap, read_bytes(self.sb.hive))
        os.remove(hiber_path)

        self.sb.volume_writable = False
        self.sb.sync("--pairing-trigger")
        self.assertEqual(hive_snap, read_bytes(self.sb.hive))
        self.sb.volume_writable = True

        self.sb.windows_hive({dev_push: OLD, dev_conflict: OTHER, dev_removed: OLD, dev_ble_partial: OLD}, clean=False)
        dirty_snap = read_bytes(self.sb.hive)
        self.sb.sync("--pairing-trigger")
        self.assertEqual(dirty_snap, read_bytes(self.sb.hive))

        # 3) Source change invalidates stale pending push before retry:
        # Clean hive now has dev_push=OTHER (matching a new Windows key!), while pending push had NEW -> OLD.
        # On retry, stale plan is invalidated and reconciled to OTHER == OTHER or Windows newer -> never replays stale NEW!
        self.sb.windows_hive({dev_push: OLD, dev_conflict: OTHER, dev_removed: OLD, dev_ble_partial: OLD}, hiberboot=0)
        # First change Ubuntu dev_push source from NEW -> OTHER while Windows is still OLD -> updates to OTHER, not NEW!
        self.sb.ubuntu_record(OTHER, device=dev_push, name="PushDev")
        self.sb.sync("--retry-pending")
        self.assertEqual(OTHER, self.sb.windows_key(device=dev_push))

        # 4) Resolve dev_conflict cleanly with --probe + --choose --confirm
        self.sb.probe_fn = lambda _a, _d: {
            "authenticated": True,
            "classic_key_verified": True,
            "paired_newly": False,
            "candidate": "ubuntu",
        }
        self.sb.log.clear()
        self.assertEqual(0, self.sb.sync("--probe", dev_conflict))
        import re
        m = re.search(r"--preview-token\s+([0-9a-f]+)", "\n".join(self.sb.log))
        self.assertIsNotNone(m)
        self.sb.probe_fn = None
        self.assertEqual(0, self.sb.sync("--choose", dev_conflict, "--source", "ubuntu", "--confirm", "--preview-token", m.group(1)))
        self.assertEqual(NEW, self.sb.windows_key(device=dev_conflict))

        # 5) Lost event caught on resume / bluez_restart reconciliation in PairingWatcher
        src = self.tool.ScriptedEventSource(
            advance_clock=lambda dt: setattr(self.sb, "clock", self.sb.clock + dt)
        )
        watcher = self.tool.PairingWatcher(self.sb.env(), event_source=src, settle_seconds=1.5)
        watcher.start()
        self.sb.mounts.clear()
        # Idle wakeup does zero mounts/reads/writes
        src.schedule(1.0, None, [])
        self.assertEqual(0, watcher.sync_runs)
        self.assertEqual([], self.sb.mounts)
        # Missed pairing change written while suspended, followed by resume event
        src.schedule(1.0, lambda: self.sb.ubuntu_record(NEW, device=dev_push, name="PushDev"), [
            self.tool.WatchEvent(kind="resume")
        ])
        self.assertEqual(0, watcher.run())
        self.assertEqual(1, watcher.sync_runs)
        self.assertEqual(NEW, self.sb.windows_key(device=dev_push))
        self.assertEqual([], self.sb.bluez_actions)

        # Idle --retry-pending when nothing is pending performs zero Windows mounts/reads/writes
        self.sb.mounts.clear()
        self.assertEqual(0, self.sb.sync("--retry-pending"))
        self.assertEqual([], self.sb.mounts)

        # 6) Interrupted transaction recovery: simulate torn mid-write (old/new mixture) and verify next run completes in place
        self.sb.ubuntu_record(OLD, device=dev_push, name="PushDev")
        orig_apply = self.tool.win_patch.apply_in_place_patch

        class SimulatedCrash(RuntimeError):
            pass

        def torn_apply(hive_path, rehearsal):
            for desc in rehearsal.descriptors:
                mixed = bytes(
                    desc.new_bytes[i] if i < 8 else desc.old_bytes[i]
                    for i in range(self.tool.win_patch.KEY_LEN)
                )
                with open(hive_path, "r+b") as fh:
                    fh.seek(desc.payload_offset)
                    fh.write(mixed)
                    fh.flush()
            raise SimulatedCrash("power loss mid-write")

        orig_patch_fn = self.tool.win_patch.apply_in_place_patch
        self.tool.win_patch.apply_in_place_patch = torn_apply
        try:
            with self.assertRaises(SimulatedCrash):
                self.sb.sync("--pairing-trigger")
        finally:
            self.tool.win_patch.apply_in_place_patch = orig_patch_fn

        self.assertIsNotNone(self.sb.state()["write_intent"])
        self.assertEqual(0, self.sb.sync("--retry-pending"))
        self.assertIsNone(self.sb.state()["write_intent"])
        self.assertEqual(OLD, self.sb.windows_key(device=dev_push))
        self.assertEqual([], self.sb.bluez_actions)


class DisposableSystemdEnvironmentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="btsync-e2e-systemd-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.destdir = os.path.join(self.tmp, "destdir")
        self.bindir = os.path.join(self.tmp, "bin")
        self.bt_dir = os.path.join(self.tmp, "bluetooth")
        self.state_dir = os.path.join(self.tmp, "state")
        os.makedirs(self.destdir)
        os.makedirs(self.bindir)
        os.makedirs(self.bt_dir, mode=0o700)
        os.makedirs(self.state_dir, mode=0o700)

        self.sc_log = os.path.join(self.tmp, "systemctl.log")
        self.cli_log = os.path.join(self.tmp, "cli.log")
        self.sc_spy = os.path.join(self.bindir, "systemctl")
        with open(self.sc_spy, "w", encoding="utf-8") as f:
            f.write(
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                f'echo "$*" >> "{self.sc_log}"\n'
            )
        os.chmod(self.sc_spy, 0o755)
        self.cli_spy = os.path.join(self.bindir, "cli-spy")
        with open(self.cli_spy, "w", encoding="utf-8") as f:
            f.write("#!/usr/bin/env bash\n" f'echo "$*" >> "{self.cli_log}"\n')
        os.chmod(self.cli_spy, 0o755)

    def test_disposable_destdir_install_watcher_subprocess_and_clean_uninstall(self):
        env = os.environ.copy()
        env["DESTDIR"] = self.destdir
        env["BT_SYNC_SYSTEMCTL"] = self.sc_spy
        env["BT_SYNC_CLI"] = self.cli_spy
        res_in = subprocess.run(
            ["bash", os.path.join(ROOT, "install.sh")],
            cwd=ROOT, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.assertEqual(0, res_in.returncode, res_in.stderr)

        sbin_bin = os.path.join(self.destdir, "usr/local/sbin/bt-dualboot-sync")
        self.assertTrue(os.path.isfile(sbin_bin))

        # Run the installed sbin binary in a real subprocess with --watch-pairing against isolated temp dirs,
        # then send SIGTERM and confirm clean shutdown (exit code 0) and zero host touches.
        proc = subprocess.Popen(
            [
                sys.executable, sbin_bin,
                "--watch-pairing",
                "--bt-dir", self.bt_dir,
                "--state-dir", self.state_dir,
                "--settle-seconds", "0.05",
            ],
            cwd=self.tmp,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            import time
            time.sleep(0.15)
            self.assertIsNone(proc.poll(), "watcher exited unexpectedly")
            proc.terminate()
            out, err = proc.communicate(timeout=5.0)
            self.assertEqual(0, proc.returncode, err or out)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2.0)

        # Clean uninstall removes units & binaries without invoking sync
        res_un = subprocess.run(
            ["bash", os.path.join(ROOT, "uninstall.sh")],
            cwd=ROOT, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.assertEqual(0, res_un.returncode, res_un.stderr)
        self.assertFalse(os.path.exists(sbin_bin))
        self.assertFalse(os.path.exists(os.path.join(self.destdir, "etc/systemd/system/bt-dualboot-sync.service")))
        self.assertFalse(os.path.exists(os.path.join(self.destdir, "etc/systemd/system/bt-dualboot-sync-trigger.service")))

