"""Tests for Issue #11: automatic export of completed Ubuntu pairings."""
import os
import unittest

from tests.support import ADAPTER, DEVICE, NEW, OLD, OTHER, EngineTestCase, needs_reged, read_bytes

SID = f"{ADAPTER}/{DEVICE}"
DEVICE2 = "AA:BB:CC:DD:EE:02"
SID2 = f"{ADAPTER}/{DEVICE2}"


@needs_reged
class PairingTriggerEngineTests(EngineTestCase):
    def test_pairing_trigger_exports_new_ubuntu_key_without_restarting_bluez(self):
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(NEW)
        self.sb.baseline(OLD, boot_id="boot-1")
        self.sb.bluez_running = True

        rc = self.sb.sync("--pairing-trigger")

        self.assertEqual(0, rc)
        self.assertEqual(NEW, self.sb.windows_key())
        self.assertEqual(NEW, self.sb.ubuntu_key())
        self.assertEqual([], self.sb.bluez_actions)
        self.assertTrue(self.sb.bluez_running)

        st = self.sb.state()
        self.assertEqual(NEW, st["devices"][SID]["baseline"])
        self.assertIsNone(st["devices"][SID]["pending"])
        # Same-boot boot_ubuntu_key history is preserved while expected/windows keys update.
        self.assertEqual(OLD, st["session_snapshot"][SID]["boot_ubuntu_key"])
        self.assertEqual(NEW, st["session_snapshot"][SID]["expected_ubuntu_key"])
        self.assertEqual(NEW, st["session_snapshot"][SID]["windows_key"])

    def test_pairing_trigger_never_stops_bluez_even_if_another_device_has_pending_pull(self):
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: OLD, DEVICE2: NEW})
        self.sb.ubuntu_record(NEW, device=DEVICE)
        self.sb.ubuntu_record(OLD, device=DEVICE2)
        self.sb.baseline(OLD, device=DEVICE, boot_id="boot-1")
        st = self.sb.state()
        st["devices"][SID2] = {"baseline": OLD, "pending": None}
        st["session_snapshot"][SID2] = {
            "boot_ubuntu_key": OLD,
            "expected_ubuntu_key": OLD,
            "ubuntu_key": OLD,
            "windows_key": OLD,
            "recorded_at": self.sb.clock,
        }
        with open(os.path.join(self.sb.state_dir, "state.json"), "w", encoding="utf-8") as f:
            import json
            json.dump(st, f)

        self.sb.bluez_running = True
        rc = self.sb.sync("--pairing-trigger")

        self.assertEqual(0, rc)
        self.assertEqual(NEW, self.sb.windows_key(device=DEVICE))
        # DEVICE2 pull is deferred because BlueZ is active and --pairing-trigger never stops BlueZ.
        self.assertEqual(OLD, self.sb.ubuntu_key(device=DEVICE2))
        self.assertEqual([], self.sb.bluez_actions)
        self.assertEqual("pull", self.sb.state()["devices"][SID2]["pending"]["direction"])

    def test_pairing_trigger_leaves_durable_pending_export_when_windows_blocked_or_unavailable(self):
        # 1) Windows mounted read-only / Fast Startup / blocked -> durable pending push
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: OLD}, hiberboot=1)
        hive_before = read_bytes(self.sb.hive)
        self.sb.ubuntu_record(NEW)
        self.sb.baseline(OLD, boot_id="boot-1")

        rc = self.sb.sync("--pairing-trigger")

        self.assertEqual(0, rc)
        self.assertEqual(hive_before, read_bytes(self.sb.hive))
        st = self.sb.state()
        self.assertEqual("push", st["devices"][SID]["pending"]["direction"])
        self.assertEqual(NEW, st["devices"][SID]["pending"]["source_key"])
        self.assertEqual(OLD, st["devices"][SID]["pending"]["target_key"])
        self.assertEqual("pending", st["last_outcome"])

        # 2) Windows completely unavailable (unmountable) during pairing-trigger -> durable pending push
        self.sb.ubuntu_record(OTHER)
        self.sb.windows_present = False
        rc_unavail = self.sb.sync("--pairing-trigger")

        self.assertEqual(self.tool.EXIT_ERROR, rc_unavail)
        st2 = self.sb.state()
        self.assertEqual("push", st2["devices"][SID]["pending"]["direction"])
        self.assertEqual(OTHER, st2["devices"][SID]["pending"]["source_key"])
        self.assertEqual(OLD, st2["devices"][SID]["pending"]["target_key"])
        self.assertEqual(OLD, st2["session_snapshot"][SID]["boot_ubuntu_key"])

        # Subsequent shutdown run when Windows is safe & available completes the pending export.
        self.sb.windows_present = True
        self.sb.windows_hive({DEVICE: OLD}, hiberboot=0)
        self.sb.bluez_running = False
        rc_stop = self.sb.sync("--shutdown")
        self.assertEqual(0, rc_stop)
        self.assertEqual(OTHER, self.sb.windows_key())
        self.assertIsNone(self.sb.state()["devices"][SID]["pending"])

    def test_pairing_trigger_respects_default_ten_second_budget_and_uninstall_skip_stop(self):
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(NEW)
        self.sb.baseline(OLD, boot_id="boot-1")

        seen_timeouts = []
        env = self.sb.env()
        orig_run = env.run

        def recording_run(cmd, **kw):
            seen_timeouts.append((cmd[0], kw.get("timeout")))
            return orig_run(cmd, **kw)

        env.run = recording_run
        rc = self.tool.main(["--pairing-trigger"], env)
        self.assertEqual(0, rc)
        self.assertTrue(seen_timeouts)
        for _cmd, tout in seen_timeouts:
            self.assertIsNotNone(tout)
            self.assertLessEqual(tout, 10.0)

        # When uninstall-skip-stop is present, --pairing-trigger is a clean no-op.
        self.sb.ubuntu_record(OTHER)
        with open(os.path.join(self.sb.state_dir, "uninstall-skip-stop"), "w", encoding="utf-8") as f:
            f.write("1\n")
        self.sb.mounts.clear()
        rc_skip = self.sb.sync("--pairing-trigger")
        self.assertEqual(0, rc_skip)
        self.assertEqual([], self.sb.mounts)
        self.assertEqual(NEW, self.sb.windows_key())


@needs_reged
class WatcherSettleCoalesceAndPartialRecordTests(EngineTestCase):
    def _dev_dir(self, device=DEVICE, adapter=ADAPTER):
        return os.path.join(self.sb.bt_dir, adapter, device)

    def test_watcher_sleeps_when_idle_with_zero_recurring_disk_scans_and_exports_in_place_repair(self):
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD, boot_id="boot-1")

        src = self.tool.ScriptedEventSource(
            advance_clock=lambda dt: setattr(self.sb, "clock", self.sb.clock + dt)
        )
        dev_dir = self._dev_dir()

        # First: 3 unrelated/empty wakeups while idle must cause zero disk scans and zero engine runs.
        src.schedule(0.0, None, [])
        src.schedule(0.0, None, [
            self.tool.WatchEvent(kind="fs", path=dev_dir, name="cache", mask=self.tool.IN_CLOSE_WRITE)
        ])
        # Next: in-place re-pair of existing device (OLD -> NEW) via atomic rename (IN_MOVED_TO).
        t_event = [0.0]

        def do_in_place_repair():
            t_event[0] = self.sb.clock
            self.sb.ubuntu_record(NEW)

        src.schedule(5.0, do_in_place_repair, [
            self.tool.WatchEvent(kind="fs", path=dev_dir, name="info", mask=self.tool.IN_MOVED_TO)
        ])

        watcher = self.tool.PairingWatcher(self.sb.env(), event_source=src, settle_seconds=1.5)
        rc = watcher.run()

        self.assertEqual(0, rc)
        self.assertEqual(1, watcher.sync_runs)
        self.assertEqual(NEW, self.sb.windows_key())
        self.assertEqual([], self.sb.bluez_actions)
        # Verify the watcher slept with timeout=None when idle, waited 1.5s settle, then returned to timeout=None.
        self.assertIsNone(src.wait_timeouts[0])
        self.assertIn(1.5, src.wait_timeouts)
        self.assertIsNone(src.wait_timeouts[-1])
        # Event-to-export latency is 1.5s (< 10s) and only 1 store scan happened after startup.
        self.assertAlmostEqual(1.5, self.sb.clock - t_event[0], places=3)
        self.assertEqual(1, watcher.post_start_scans)

    def test_watcher_coalesces_burst_across_multiple_devices_into_single_engine_run(self):
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: OLD, DEVICE2: OLD})
        self.sb.ubuntu_record(OLD, device=DEVICE)
        self.sb.ubuntu_record(OLD, device=DEVICE2)
        self.sb.baseline(OLD, device=DEVICE, boot_id="boot-1")
        st = self.sb.state()
        st["devices"][SID2] = {"baseline": OLD, "pending": None}
        st["session_snapshot"][SID2] = {
            "boot_ubuntu_key": OLD,
            "expected_ubuntu_key": OLD,
            "ubuntu_key": OLD,
            "windows_key": OLD,
            "recorded_at": self.sb.clock,
        }
        with open(os.path.join(self.sb.state_dir, "state.json"), "w", encoding="utf-8") as f:
            import json
            json.dump(st, f)

        src = self.tool.ScriptedEventSource(
            advance_clock=lambda dt: setattr(self.sb, "clock", self.sb.clock + dt)
        )
        d1 = self._dev_dir(DEVICE)
        d2 = self._dev_dir(DEVICE2)

        # Burst of 4 writes spaced 0.4s apart (< 1.5s settle window) across DEVICE and DEVICE2.
        src.schedule(0.0, lambda: self.sb.ubuntu_record(NEW, device=DEVICE), [
            self.tool.WatchEvent(kind="fs", path=d1, name="info", mask=self.tool.IN_MODIFY)
        ])
        src.schedule(0.4, lambda: self.sb.ubuntu_record(OTHER, device=DEVICE), [
            self.tool.WatchEvent(kind="fs", path=d1, name="info", mask=self.tool.IN_CLOSE_WRITE)
        ])
        src.schedule(0.4, lambda: self.sb.ubuntu_record(NEW, device=DEVICE2), [
            self.tool.WatchEvent(kind="fs", path=d2, name="info", mask=self.tool.IN_MOVED_TO)
        ])
        src.schedule(0.4, None, [
            self.tool.WatchEvent(kind="fs", path=d2, name="info", mask=self.tool.IN_ATTRIB)
        ])

        watcher = self.tool.PairingWatcher(self.sb.env(), event_source=src, settle_seconds=1.5)
        t0 = self.sb.clock
        rc = watcher.run()

        self.assertEqual(0, rc)
        # All 4 events across both devices coalesced into exactly 1 run_sync call!
        self.assertEqual(1, watcher.sync_runs)
        self.assertEqual(OTHER, self.sb.windows_key(device=DEVICE))
        self.assertEqual(NEW, self.sb.windows_key(device=DEVICE2))
        # Total time: 0.4 + 0.4 + 0.4 + 1.5 = 2.7s (< 10s).
        self.assertAlmostEqual(2.7, self.sb.clock - t0, places=3)

    def test_watcher_waits_for_partial_unsettled_record_to_complete_before_invoking_engine(self):
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD, boot_id="boot-1")

        src = self.tool.ScriptedEventSource(
            advance_clock=lambda dt: setattr(self.sb, "clock", self.sb.clock + dt)
        )
        dev_dir = self._dev_dir()
        info_path = os.path.join(dev_dir, "info")

        def write_partial_no_linkkey():
            with open(info_path, "w", encoding="utf-8") as f:
                f.write("[General]\nName=Noise 3\nTrusted=true\n")

        def write_partial_incomplete_linkkey():
            with open(info_path, "w", encoding="utf-8") as f:
                f.write(f"[General]\nName=Noise 3\n\n[LinkKey]\nKey={NEW}\n")

        # Step 1 (t=0.0): partial write with only [General]
        src.schedule(0.0, write_partial_no_linkkey, [
            self.tool.WatchEvent(kind="fs", path=dev_dir, name="info", mask=self.tool.IN_MODIFY)
        ])
        # Step 2 (t=1.8, after first 1.5s settle fires at t=1.5): partial [LinkKey] missing Type/PINLength
        src.schedule(1.8, write_partial_incomplete_linkkey, [
            self.tool.WatchEvent(kind="fs", path=dev_dir, name="info", mask=self.tool.IN_CLOSE_WRITE)
        ])
        # Step 3 (t=3.6, after second settle fires at t=3.3): complete record written
        src.schedule(1.8, lambda: self.sb.ubuntu_record(NEW), [
            self.tool.WatchEvent(kind="fs", path=dev_dir, name="info", mask=self.tool.IN_MOVED_TO)
        ])

        watcher = self.tool.PairingWatcher(self.sb.env(), event_source=src, settle_seconds=1.5)
        rc = watcher.run()

        self.assertEqual(0, rc)
        # Engine was NOT called during the two partial states; called exactly once after record completed!
        self.assertEqual(1, watcher.sync_runs)
        self.assertGreaterEqual(watcher.partial_deferrals, 2)
        self.assertEqual(NEW, self.sb.windows_key())
        self.assertEqual("in_sync", self.sb.state()["devices"][SID]["outcome"])


@needs_reged
class SelfGeneratedImportAndDeletionTests(EngineTestCase):
    def _dev_dir(self, device=DEVICE, adapter=ADAPTER):
        return os.path.join(self.sb.bt_dir, adapter, device)

    def test_self_generated_import_and_choose_windows_do_not_trigger_rerun_loop(self):
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD, boot_id="boot-1")

        src = self.tool.ScriptedEventSource(
            advance_clock=lambda dt: setattr(self.sb, "clock", self.sb.clock + dt)
        )
        dev_dir = self._dev_dir()

        # 1) Simulate a Windows -> Ubuntu import via normal sync (_apply_linux_updates writes info).
        def simulate_pull_import():
            self.sb.windows_hive({DEVICE: NEW})
            rc_pull = self.sb.sync()
            self.assertEqual(0, rc_pull)
            self.assertEqual(NEW, self.sb.ubuntu_key())

        src.schedule(0.0, simulate_pull_import, [
            self.tool.WatchEvent(kind="fs", path=dev_dir, name=".info.tmp-123", mask=self.tool.IN_CLOSE_WRITE),
            self.tool.WatchEvent(kind="fs", path=dev_dir, name="info", mask=self.tool.IN_MOVED_TO),
        ])

        # 2) Simulate an explicit --choose --source windows --confirm import of OTHER.
        def simulate_choose_windows_import():
            self.sb.windows_hive({DEVICE: OTHER})
            self.sb.ubuntu_record(NEW)
            # Clear baseline to create conflict resolved by --choose --source windows --confirm
            st = self.sb.state()
            st["devices"][SID]["baseline"] = None
            with open(os.path.join(self.sb.state_dir, "state.json"), "w", encoding="utf-8") as f:
                import json
                json.dump(st, f)
            rc_ch = self.sb.sync("--choose", DEVICE, "--source", "windows", "--confirm")
            self.assertEqual(0, rc_ch)
            self.assertEqual(OTHER, self.sb.ubuntu_key())

        src.schedule(2.0, simulate_choose_windows_import, [
            self.tool.WatchEvent(kind="fs", path=dev_dir, name="info", mask=self.tool.IN_MOVED_TO),
        ])

        # 3) Finally, a genuine Ubuntu re-pair (OTHER -> OLD) must NOT be suppressed.
        src.schedule(2.0, lambda: self.sb.ubuntu_record(OLD), [
            self.tool.WatchEvent(kind="fs", path=dev_dir, name="info", mask=self.tool.IN_MOVED_TO),
        ])

        watcher = self.tool.PairingWatcher(self.sb.env(), event_source=src, settle_seconds=1.5)
        rc = watcher.run()

        self.assertEqual(0, rc)
        self.assertEqual(2, watcher.suppressed_imports)
        self.assertEqual(1, watcher.sync_runs)
        self.assertEqual(OLD, self.sb.windows_key())

    def test_record_and_directory_deletion_updates_watches_without_writing_or_resurrecting(self):
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: OLD, DEVICE2: OLD})
        self.sb.ubuntu_record(OLD, device=DEVICE)
        self.sb.ubuntu_record(OLD, device=DEVICE2)
        self.sb.baseline(OLD, device=DEVICE, boot_id="boot-1")
        st = self.sb.state()
        st["devices"][SID2] = {"baseline": OLD, "pending": None}
        st["session_snapshot"][SID2] = {
            "boot_ubuntu_key": OLD,
            "expected_ubuntu_key": OLD,
            "ubuntu_key": OLD,
            "windows_key": OLD,
            "recorded_at": self.sb.clock,
        }
        with open(os.path.join(self.sb.state_dir, "state.json"), "w", encoding="utf-8") as f:
            import json
            json.dump(st, f)

        hive_before = read_bytes(self.sb.hive)
        src = self.tool.ScriptedEventSource(
            advance_clock=lambda dt: setattr(self.sb, "clock", self.sb.clock + dt)
        )
        d1 = self._dev_dir(DEVICE)
        d2 = self._dev_dir(DEVICE2)

        def remove_records():
            import shutil
            os.remove(os.path.join(d1, "info"))
            shutil.rmtree(d2)

        src.schedule(0.0, remove_records, [
            self.tool.WatchEvent(kind="fs", path=d1, name="info", mask=self.tool.IN_DELETE),
            self.tool.WatchEvent(kind="fs", path=d2, name="", mask=self.tool.IN_DELETE_SELF),
        ])

        watcher = self.tool.PairingWatcher(self.sb.env(), event_source=src, settle_seconds=1.5)
        rc = watcher.run()

        self.assertEqual(0, rc)
        self.assertEqual(0, watcher.sync_runs)
        self.assertEqual(2, watcher.removed_records)
        self.assertEqual({}, watcher.tracked_keys)
        self.assertNotIn(os.path.normpath(d2), src.watched_directories())
        self.assertIsNone(self.sb.ubuntu_key(device=DEVICE))
        self.assertIsNone(self.sb.ubuntu_key(device=DEVICE2))
        self.assertEqual(hive_before, read_bytes(self.sb.hive))


@needs_reged
class WatchRecoveryAndInitialReconciliationTests(EngineTestCase):
    def test_initial_reconciliation_catches_missed_pairing_event_without_resetting_same_boot_history(self):
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(OLD)
        self.sb.bluez_running = False
        self.assertEqual(0, self.sb.sync("--boot"))
        self.assertEqual(OLD, self.sb.state()["session_snapshot"][SID]["boot_ubuntu_key"])

        # Pairing change happens in Ubuntu BEFORE the watcher starts (or while watcher was stopped).
        self.sb.bluez_running = True
        self.sb.ubuntu_record(NEW)

        src = self.tool.ScriptedEventSource(
            advance_clock=lambda dt: setattr(self.sb, "clock", self.sb.clock + dt)
        )
        watcher = self.tool.PairingWatcher(self.sb.env(), event_source=src, settle_seconds=1.5)
        rc = watcher.run()

        self.assertEqual(0, rc)
        self.assertEqual(1, watcher.sync_runs)
        self.assertEqual(NEW, self.sb.windows_key())
        self.assertEqual([], self.sb.bluez_actions)
        st = self.sb.state()
        # Same-boot boot_ubuntu_key history is preserved!
        self.assertEqual(OLD, st["session_snapshot"][SID]["boot_ubuntu_key"])
        self.assertEqual(NEW, st["session_snapshot"][SID]["expected_ubuntu_key"])
        self.assertEqual(NEW, st["devices"][SID]["baseline"])

    def test_recovers_watches_across_bt_dir_recreation_adapter_hotplug_bluez_restart_and_resume(self):
        import shutil
        ADAPTER2 = "11:22:33:44:55:66"
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.baseline(OLD, boot_id="boot-1")
        # Start with /var/lib/bluetooth completely missing
        if os.path.exists(self.sb.bt_dir):
            shutil.rmtree(self.sb.bt_dir)

        src = self.tool.ScriptedEventSource(
            advance_clock=lambda dt: setattr(self.sb, "clock", self.sb.clock + dt)
        )
        parent_dir = os.path.dirname(self.sb.bt_dir)

        # 1) Recreate bt_dir and hotplug ADAPTER and ADAPTER2, plus write NEW record under ADAPTER/DEVICE
        def recreate_bt_dir_and_adapters():
            self.sb.ubuntu_record(NEW, device=DEVICE, adapter=ADAPTER)
            os.makedirs(os.path.join(self.sb.bt_dir, ADAPTER2), exist_ok=True)

        src.schedule(0.0, recreate_bt_dir_and_adapters, [
            self.tool.WatchEvent(
                kind="fs", path=parent_dir, name=os.path.basename(self.sb.bt_dir),
                mask=self.tool.IN_CREATE | self.tool.IN_ISDIR, is_dir=True,
            ),
        ])

        # 2) Simulate BlueZ restart while Windows is temporarily read-only and Ubuntu re-pairs to OTHER
        def repair_while_windows_readonly():
            self.sb.volume_writable = False
            self.sb.ubuntu_record(OTHER, device=DEVICE, adapter=ADAPTER)

        src.schedule(2.0, repair_while_windows_readonly, [
            self.tool.WatchEvent(kind="bluez_restart"),
        ])

        # 3) Simulate suspend/resume when Windows becomes writable again -> pending push completes!
        def resume_with_writable_windows():
            self.sb.volume_writable = True

        src.schedule(2.0, resume_with_writable_windows, [
            self.tool.WatchEvent(kind="resume"),
        ])

        watcher = self.tool.PairingWatcher(self.sb.env(), event_source=src, settle_seconds=1.5)
        rc = watcher.run()

        self.assertEqual(0, rc)
        self.assertEqual(3, watcher.sync_runs)
        self.assertEqual(OTHER, self.sb.windows_key())
        self.assertIsNone(self.sb.state()["devices"][SID]["pending"])
        watched = src.watched_directories()
        self.assertIn(os.path.normpath(self.sb.bt_dir), watched)
        self.assertIn(os.path.normpath(os.path.join(self.sb.bt_dir, ADAPTER)), watched)
        self.assertIn(os.path.normpath(os.path.join(self.sb.bt_dir, ADAPTER, DEVICE)), watched)
        self.assertIn(os.path.normpath(os.path.join(self.sb.bt_dir, ADAPTER2)), watched)


@needs_reged
class RealInotifyEndToEndTests(EngineTestCase):
    def test_real_kernel_inotify_detects_new_and_in_place_repaired_devices_under_ten_seconds(self):
        import time
        self.sb.boot_id = "boot-1"
        self.sb.windows_hive({DEVICE: OLD, DEVICE2: OLD})
        self.sb.ubuntu_record(OLD, device=DEVICE)
        self.sb.baseline(OLD, device=DEVICE, boot_id="boot-1")
        st = self.sb.state()
        st["devices"][SID2] = {"baseline": OLD, "pending": None}
        st["session_snapshot"][SID2] = {
            "boot_ubuntu_key": OLD,
            "expected_ubuntu_key": OLD,
            "ubuntu_key": OLD,
            "windows_key": OLD,
            "recorded_at": self.sb.clock,
        }
        with open(os.path.join(self.sb.state_dir, "state.json"), "w", encoding="utf-8") as f:
            import json
            json.dump(st, f)

        env = self.sb.env()
        env.now = time.time
        src = self.tool.InotifyEventSource()
        watcher = self.tool.PairingWatcher(env, event_source=src, settle_seconds=0.05)
        watcher.start()
        try:
            t0 = time.monotonic()
            # 1) In-place re-pair of existing DEVICE (atomic temp write + os.replace)
            dev1_dir = os.path.join(self.sb.bt_dir, ADAPTER, DEVICE)
            tmp_info = os.path.join(dev1_dir, ".info.bluez-tmp")
            with open(tmp_info, "w", encoding="utf-8") as f:
                f.write(
                    f"[General]\nName=Noise 3\nTrusted=true\nBlocked=false\n\n"
                    f"[LinkKey]\nKey={NEW}\nType=4\nPINLength=0\n"
                )
            os.replace(tmp_info, os.path.join(dev1_dir, "info"))

            # 2) New device directory creation + info write for DEVICE2
            self.sb.ubuntu_record(OTHER, device=DEVICE2)

            # Pump real inotify events and settle timer
            deadline = time.monotonic() + 3.0
            while watcher.sync_runs < 1 and time.monotonic() < deadline:
                now = env.now()
                if watcher.pending_deadline is not None and now >= watcher.pending_deadline:
                    watcher._evaluate_settled_changes()
                    break
                wait_s = 0.05 if watcher.pending_deadline is None else max(0.0, watcher.pending_deadline - now)
                evs = src.wait_events(min(wait_s, 0.1))
                now = env.now()
                for ev in evs:
                    watcher._handle_event(ev, now)
                if watcher.pending_deadline is not None and env.now() >= watcher.pending_deadline:
                    watcher._evaluate_settled_changes()

            elapsed = time.monotonic() - t0
            self.assertEqual(1, watcher.sync_runs)
            self.assertLess(elapsed, 10.0)
            self.assertEqual(NEW, self.sb.windows_key(device=DEVICE))
            self.assertEqual(OTHER, self.sb.windows_key(device=DEVICE2))
            self.assertEqual([], self.sb.bluez_actions)
        finally:
            src.close()


class SpikeAndMeasurementsDocTests(unittest.TestCase):
    def test_spike_document_records_mechanism_comparison_and_idle_cpu_rss_measurements(self):
        from tests.support import ROOT
        spike_doc = os.path.join(ROOT, "docs", "pairing-trigger-spike.md")
        self.assertTrue(os.path.isfile(spike_doc), "docs/pairing-trigger-spike.md must exist")
        with open(spike_doc, encoding="utf-8") as f:
            text = f.read()
        for expected in (
            "BlueZ 5.85",
            "systemd 259",
            "inotify",
            "VmRSS",
            "0.0%",
            "syscr",
            "--watch-pairing",
        ):
            self.assertIn(expected, text)


if __name__ == "__main__":
    unittest.main()
