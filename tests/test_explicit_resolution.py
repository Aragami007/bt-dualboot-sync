"""Tests for Issue #9: explicit --choose resolution, bounded --probe, and setup/partial guidance."""
import os
import re
import subprocess
import unittest

from tests.support import ADAPTER, DEVICE, NEW, OLD, OTHER, EngineTestCase, needs_reged

SID = f"{ADAPTER}/{DEVICE}"


def _extract_preview_token(logs):
    joined = "\n".join(logs)
    m = re.search(r"--preview-token\s+([0-9a-fA-F]+)", joined)
    return m.group(1) if m else None


@needs_reged
class ChooseCommandTests(EngineTestCase):
    def test_choose_preview_shows_redacted_action_without_writing_or_probing(self):
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(OLD, name="Noise 3")
        before = self.sb.snapshot()
        self.sb.log.clear()

        rc = self.sb.sync("--choose", DEVICE, "--source", "windows")

        self.assertEqual(0, rc)
        self.assertNothingChanged(before)
        self.assertTrue(all(not w for _, w in self.sb.mounts))
        self.assertEqual([], self.sb.bluez_actions)
        joined = "\n".join(self.sb.log)
        self.assertIn("preview", joined.lower())
        self.assertIn("windows -> ubuntu", joined.lower())
        self.assertIn(SID, joined)
        self.assertIn("--confirm", joined)
        self.assertIn("--preview-token", joined)
        self.assertIn("sha256:", joined)
        for secret in (OLD, NEW):
            self.assertNotIn(secret, joined)

    def test_choose_windows_confirm_updates_ubuntu_with_bluez_coordination_and_preserves_metadata(self):
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(OLD, name="Noise 3", key_type=6)
        self.sb.bluez_running = True
        self.sb.bluez_powered = False

        self.assertEqual(0, self.sb.sync("--choose", DEVICE, "--source", "windows"))
        token = _extract_preview_token(self.sb.log)
        self.assertIsNotNone(token)
        self.sb.log.clear()

        rc = self.sb.sync("--choose", DEVICE, "--source", "windows", "--confirm", "--preview-token", token)

        self.assertEqual(0, rc)
        self.assertEqual(NEW, self.sb.ubuntu_key())
        self.assertEqual(NEW, self.sb.windows_key())
        self.assertIn("Type=6", self.sb.ubuntu_info())
        self.assertEqual(["stop", "start", f"set_powered:{ADAPTER}:False"], self.sb.bluez_actions)
        self.assertTrue(all(not w for _, w in self.sb.mounts))
        st = self.sb.state()
        self.assertEqual(NEW, st["devices"][SID]["baseline"])
        self.assertEqual("in_sync", st["devices"][SID]["outcome"])
        for secret in (OLD, NEW):
            self.assertNotIn(secret, "\n".join(self.sb.log))
        # Subsequent ordinary sync stays in sync without writes
        self.sb.mounts.clear()
        self.assertEqual(0, self.sb.sync("--no-restart"))

    def test_choose_ubuntu_confirm_patches_windows_in_place_via_safe_writer(self):
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(NEW, name="Noise 3")
        self.sb.volumes = [
            {"device": "/dev/nvme0n1p3", "fstype": "ntfs", "uuid": "WIN-UUID-1", "partuuid": "P-1"},
        ]

        self.assertEqual(0, self.sb.sync("--choose", DEVICE, "--source", "ubuntu"))
        token = _extract_preview_token(self.sb.log)
        self.assertIsNotNone(token)
        self.sb.log.clear()

        rc = self.sb.sync("--choose", DEVICE, "--source", "ubuntu", "--confirm", "--preview-token", token)

        self.assertEqual(0, rc)
        self.assertEqual(NEW, self.sb.windows_key())
        self.assertEqual(NEW, self.sb.ubuntu_key())
        self.assertEqual([], self.sb.bluez_actions)
        self.assertTrue(any(w for _, w in self.sb.mounts))
        self.assertTrue(any(b.startswith("SYSTEM-") for b in self.sb.backups()))
        st = self.sb.state()
        self.assertEqual(NEW, st["devices"][SID]["baseline"])
        self.assertEqual("in_sync", st["devices"][SID]["outcome"])
        self.assertIsNone(st["write_intent"])

    def test_choose_refuses_when_preconditions_change_between_preview_and_commit(self):
        # 1) Key changes between preview and commit -> token mismatch refuses cleanly
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(OLD)
        self.assertEqual(0, self.sb.sync("--choose", DEVICE, "--source", "windows"))
        token = _extract_preview_token(self.sb.log)
        self.sb.windows_hive({DEVICE: OTHER})
        before = self.sb.snapshot()
        self.sb.log.clear()

        rc = self.sb.sync("--choose", DEVICE, "--source", "windows", "--confirm", "--preview-token", token)

        self.assertEqual(self.tool.EXIT_NEEDS_ATTENTION, rc)
        self.assertEqual(OLD, self.sb.ubuntu_key())
        self.assertEqual(OTHER, self.sb.windows_key())
        self.assertIn("changed", "\n".join(self.sb.log).lower())

        # 2) Ubuntu record disappears between preview and commit
        self.setUp()
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(OLD)
        self.assertEqual(0, self.sb.sync("--choose", DEVICE, "--source", "windows"))
        token = _extract_preview_token(self.sb.log)
        os.remove(os.path.join(self.sb.bt_dir, ADAPTER, DEVICE, "info"))
        rc = self.sb.sync("--choose", DEVICE, "--source", "windows", "--confirm", "--preview-token", token)
        self.assertEqual(self.tool.EXIT_NEEDS_ATTENTION, rc)
        self.assertFalse(os.path.exists(os.path.join(self.sb.bt_dir, ADAPTER, DEVICE, "info")))

        # 3) Windows installation identity changes between preview and commit
        self.setUp()
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(OLD)
        self.sb.volumes = [{"device": "/dev/nvme0n1p3", "fstype": "ntfs", "uuid": "WIN-UUID-1"}]
        self.assertEqual(self.tool.EXIT_NEEDS_ATTENTION, self.sb.sync("--no-restart"))  # records WIN-UUID-1
        self.assertEqual(0, self.sb.sync("--choose", DEVICE, "--source", "windows"))
        token = _extract_preview_token(self.sb.log)
        self.sb.volumes = [{"device": "/dev/sdb3", "fstype": "ntfs", "uuid": "WIN-UUID-2"}]
        rc = self.sb.sync("--choose", DEVICE, "--source", "windows", "--confirm", "--preview-token", token)
        self.assertEqual(self.tool.EXIT_NEEDS_ATTENTION, rc)
        self.assertEqual(OLD, self.sb.ubuntu_key())

        # 4) Ubuntu record mutates while BlueZ is stopping during --source windows --confirm
        self.setUp()
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(OLD)
        self.assertEqual(0, self.sb.sync("--choose", DEVICE, "--source", "windows"))
        token = _extract_preview_token(self.sb.log)
        self.sb.on_bluez_stop = lambda: self.sb.ubuntu_record(OTHER)
        rc = self.sb.sync("--choose", DEVICE, "--source", "windows", "--confirm", "--preview-token", token)
        self.assertEqual(self.tool.EXIT_NEEDS_ATTENTION, rc)
        self.assertEqual(OTHER, self.sb.ubuntu_key())

        # 5) Safety gate (Fast Startup) blocks --choose --source ubuntu --confirm
        self.setUp()
        self.sb.windows_hive({DEVICE: OLD}, hiberboot=1)
        self.sb.ubuntu_record(NEW)
        self.assertEqual(0, self.sb.sync("--choose", DEVICE, "--source", "ubuntu"))
        token = _extract_preview_token(self.sb.log)
        rc = self.sb.sync("--choose", DEVICE, "--source", "ubuntu", "--confirm", "--preview-token", token)
        self.assertEqual(self.tool.EXIT_NEEDS_ATTENTION, rc)
        self.assertEqual(OLD, self.sb.windows_key())

    def test_choose_dry_run_confirm_is_preview_only_and_lock_busy_returns_busy(self):
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(OLD)
        before = self.sb.snapshot()

        rc_dry = self.sb.sync("--choose", DEVICE, "--source", "windows", "--confirm", "--dry-run")
        self.assertEqual(0, rc_dry)
        self.assertNothingChanged(before)

        with self.tool.exclusive_sync_lock(self.sb.state_dir, timeout=0.5):
            rc_busy = self.sb.sync("--choose", DEVICE, "--source", "windows", "--confirm")
        self.assertEqual(self.tool.EXIT_BUSY, rc_busy)
        self.assertEqual(OLD, self.sb.ubuntu_key())

    def test_choose_rejects_ambiguous_mac_across_adapters_until_sid_given(self):
        adapter2 = "11:22:33:44:55:66"
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(OLD, adapter=ADAPTER)
        self.sb.ubuntu_record(OTHER, adapter=adapter2)

        rc_ambig = self.sb.sync("--choose", DEVICE, "--source", "windows")
        self.assertEqual(self.tool.EXIT_ERROR, rc_ambig)
        self.assertIn("multiple adapters", "\n".join(self.sb.log).lower())

        self.sb.log.clear()
        rc_sid = self.sb.sync("--choose", SID, "--source", "windows", "--confirm")
        self.assertEqual(0, rc_sid)
        self.assertEqual(NEW, self.sb.ubuntu_key(adapter=ADAPTER))
        self.assertEqual(OTHER, self.sb.ubuntu_key(adapter=adapter2))


@needs_reged
class ProbeCommandTests(EngineTestCase):
    def test_positive_probe_evidence_records_candidate_without_touching_other_os(self):
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(NEW, name="Noise 3")
        calls = []

        def ok_probe(adapter, dev):
            calls.append((adapter, dev))
            return {
                "authenticated": True,
                "classic_key_verified": True,
                "paired_newly": False,
                "candidate": "ubuntu",
            }

        self.sb.probe_fn = ok_probe
        self.sb.log.clear()

        rc = self.sb.sync("--probe", DEVICE)

        self.assertEqual(0, rc)
        self.assertEqual([(ADAPTER, DEVICE)], calls)
        # Neither OS pairing store was mutated by --probe; Windows was mounted read-only.
        self.assertEqual(OLD, self.sb.windows_key())
        self.assertEqual(NEW, self.sb.ubuntu_key())
        self.assertTrue(all(not w for _, w in self.sb.mounts))
        st = self.sb.state()
        pe = st["devices"][SID]["probe_evidence"]
        self.assertEqual("ubuntu", pe["candidate"])
        self.assertTrue(pe["authenticated"])
        self.assertTrue(pe["classic_key_verified"])
        self.assertFalse(pe["paired_newly"])
        self.assertEqual(self.tool.key_fingerprint(NEW), pe["key_fingerprint"])
        joined = "\n".join(self.sb.log)
        self.assertIn("--choose", joined)
        self.assertIn("--source ubuntu", joined)
        self.assertIn("--preview-token", joined)
        for secret in (OLD, NEW):
            self.assertNotIn(secret, joined)

        # --status afterward points straight to the verified candidate's --choose remedy without calling probe
        self.sb.probe_fn = None
        self.sb.log.clear()
        self.assertEqual(0, self.sb.sync("--status"))
        status_out = "\n".join(self.sb.log)
        self.assertIn("--choose", status_out)
        self.assertIn("--source ubuntu", status_out)

    def test_unresolved_probe_outcomes_leave_needs_attention_and_never_infer_windows(self):
        cases = [
            ("missing_key", lambda a, d: {"authenticated": False, "classic_key_verified": False,
                                          "paired_newly": False, "reason": "br-connection-key-missing"}),
            ("unavailable", lambda a, d: {"authenticated": False, "classic_key_verified": False,
                                          "paired_newly": False, "reason": "device unavailable"}),
            ("paired_newly", lambda a, d: {"authenticated": True, "classic_key_verified": True,
                                           "paired_newly": True, "candidate": "ubuntu"}),
            ("unproven_key", lambda a, d: {"authenticated": True, "classic_key_verified": False,
                                           "paired_newly": False}),
            ("bare_bool", lambda a, d: True),
            ("mismatched_fp", lambda a, d: {"authenticated": True, "classic_key_verified": True,
                                            "paired_newly": False, "candidate": "ubuntu",
                                            "key_fingerprint": self.tool.key_fingerprint(OTHER)}),
            ("timeout_exc", lambda a, d: (_ for _ in ()).throw(subprocess.TimeoutExpired(["bluetoothctl"], 5.0))),
        ]
        for label, probe_fn in cases:
            with self.subTest(label=label):
                self.setUp()
                self.sb.windows_hive({DEVICE: OLD})
                self.sb.ubuntu_record(NEW)
                self.sb.probe_fn = probe_fn
                self.sb.log.clear()

                rc = self.sb.sync("--probe", DEVICE)

                self.assertEqual(self.tool.EXIT_NEEDS_ATTENTION, rc)
                self.assertEqual(OLD, self.sb.windows_key())
                self.assertEqual(NEW, self.sb.ubuntu_key())
                self.assertTrue(all(not w for _, w in self.sb.mounts))
                st = self.sb.state()
                self.assertEqual("needs_attention", st["devices"][SID]["outcome"])
                self.assertNotIn("probe_evidence", st["devices"][SID])
                joined = "\n".join(self.sb.log)
                self.assertIn("needs_attention", joined)
                for secret in (OLD, NEW, OTHER):
                    self.assertNotIn(secret, joined)

    def test_two_invalid_candidates_leave_needs_attention_without_probing(self):
        self.sb.ubuntu_record(NEW)
        # Corrupt Ubuntu info (missing Type=/PINLength=) and invalid Windows value (wrong length)
        info_path = os.path.join(self.sb.bt_dir, ADAPTER, DEVICE, "info")
        with open(info_path, "w") as f:
            f.write(f"[General]\nName=Bad\n[LinkKey]\nKey={NEW}\n")
        from tests.hive_builder import Key, binary, build_hive, dword
        from tests.support import plain
        root = Key("ROOT", children=[
            Key("Select", {"Current": dword(1)}),
            Key("ControlSet001", children=[
                Key("Control", children=[Key("Session Manager", children=[Key("Power", {"HiberbootEnabled": dword(0)})])]),
                Key("Services", children=[Key("BTHPORT", children=[Key("Parameters", children=[
                    Key("Keys", children=[Key(plain(ADAPTER), values={plain(DEVICE): binary(b"\x01\x02")})])
                ])])]),
            ]),
        ])
        with open(self.sb.hive, "wb") as f:
            f.write(build_hive(root))

        # Keep default probe_fn=None -> fails if env.probe is ever invoked
        rc = self.sb.sync("--probe", DEVICE)

        self.assertEqual(self.tool.EXIT_NEEDS_ATTENTION, rc)
        self.assertEqual("needs_attention", self.sb.state()["devices"][SID]["outcome"])

    def test_probe_never_runs_from_status_dry_run_boot_shutdown_choose_or_normal_sync(self):
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(NEW)
        # Sandbox default probe raises AssertionError if called.
        for args in (
            ("--status",),
            ("--dry-run",),
            ("--boot",),
            ("--shutdown",),
            ("--no-restart",),
            ("--choose", DEVICE, "--source", "ubuntu"),
        ):
            with self.subTest(args=args):
                self.sb.sync(*args)

        rc_bad1 = self.sb.sync("--probe", "--status")
        rc_bad2 = self.sb.sync("--probe", "--dry-run")
        self.assertEqual(self.tool.EXIT_ERROR, rc_bad1)
        self.assertEqual(self.tool.EXIT_ERROR, rc_bad2)

    def test_probe_then_choose_resolves_and_changed_key_invalidates_probe_evidence(self):
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(NEW, name="Noise 3")
        self.sb.volumes = [{"device": "/dev/nvme0n1p3", "fstype": "ntfs", "uuid": "WIN-UUID-1"}]
        self.sb.probe_fn = lambda a, d: {
            "authenticated": True,
            "classic_key_verified": True,
            "paired_newly": False,
            "candidate": "ubuntu",
        }
        self.assertEqual(0, self.sb.sync("--probe", DEVICE))
        token = _extract_preview_token(self.sb.log)
        self.assertIsNotNone(token)

        # If key changes before --choose --confirm, commit refuses and status no longer trusts stale probe
        self.sb.ubuntu_record(OTHER, name="Noise 3")
        rc_changed = self.sb.sync("--choose", DEVICE, "--source", "ubuntu", "--confirm", "--preview-token", token)
        self.assertEqual(self.tool.EXIT_NEEDS_ATTENTION, rc_changed)
        self.assertEqual(OLD, self.sb.windows_key())

        self.sb.probe_fn = None
        self.sb.log.clear()
        self.sb.sync("--status")
        status_out = "\n".join(self.sb.log)
        self.assertNotIn("probe verified", status_out.lower())

        # Re-probe valid NEW/OTHER, then commit cleanly via --choose
        self.sb.probe_fn = lambda a, d: {
            "authenticated": True,
            "classic_key_verified": True,
            "paired_newly": False,
            "candidate": "ubuntu",
        }
        self.assertEqual(0, self.sb.sync("--probe", DEVICE))
        token2 = _extract_preview_token(self.sb.log)
        self.sb.probe_fn = None
        rc_ok = self.sb.sync("--choose", DEVICE, "--source", "ubuntu", "--confirm", "--preview-token", token2)
        self.assertEqual(0, rc_ok)
        self.assertEqual(OTHER, self.sb.windows_key())
        self.assertEqual("in_sync", self.sb.state()["devices"][SID]["outcome"])


@needs_reged
class GuidanceAndRealProbeTests(EngineTestCase):
    def test_status_explains_pair_once_missing_records_partial_ble_and_create_limits(self):
        dev_win_only = "22:33:44:55:66:77"
        dev_ubu_only = "33:44:55:66:77:88"
        self.sb.windows_hive({DEVICE: NEW, dev_win_only: OLD})
        self.sb.ubuntu_record(OLD, device=DEVICE, name="Conflict")
        self.sb.ubuntu_record(OLD, device=dev_ubu_only, name="UbuntuOnly")
        self.sb.log.clear()

        rc = self.sb.sync("--status")

        self.assertEqual(0, rc)
        joined = "\n".join(self.sb.log)
        self.assertIn("pair once in Ubuntu", joined)
        self.assertIn("experimental --create", joined)
        self.assertIn("Type=4, PINLength=0", joined)
        self.assertIn("pair once in Windows", joined)
        self.assertIn("--probe", joined)
        self.assertIn("--choose", joined)

    def test_real_env_wires_bounded_probe_connection_and_verifies_bredr_without_pairing(self):
        env = self.tool.real_env()
        self.assertIs(env.probe, self.tool.probe_connection)

        self.sb.ubuntu_record(NEW, name="Noise 3")

        def make_run(connect_rc=0, connect_out="Connection successful", btmgmt_out=None,
                     btmgmt_rc=0, mutate_key=False, paired="yes", connected="yes"):
            def fake_run(cmd, **kw):
                if cmd[:3] == ["systemctl", "is-active", "--quiet"]:
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                if cmd[:2] == ["bluetoothctl", "info"]:
                    return subprocess.CompletedProcess(
                        cmd, 0, f"Device {DEVICE}\n\tPaired: {paired}\n\tConnected: {connected}\n", ""
                    )
                if len(cmd) >= 4 and cmd[0] == "bluetoothctl" and cmd[-2] == "connect":
                    if mutate_key:
                        self.sb.ubuntu_record(OTHER, name="Noise 3")
                    return subprocess.CompletedProcess(cmd, connect_rc, connect_out, "")
                if cmd == ["btmgmt", "con"]:
                    out = btmgmt_out if btmgmt_out is not None else f"{DEVICE} type BR/EDR\n"
                    return subprocess.CompletedProcess(cmd, btmgmt_rc, out, "")
                raise AssertionError(f"unexpected probe command: {cmd!r}")
            return fake_run

        ok_res = self.tool.probe_connection(ADAPTER, DEVICE, bt_dir=self.sb.bt_dir, run_fn=make_run())
        self.assertTrue(ok_res["authenticated"])
        self.assertTrue(ok_res["classic_key_verified"])
        self.assertFalse(ok_res["paired_newly"])
        self.assertEqual("ubuntu", ok_res["candidate"])

        miss_res = self.tool.probe_connection(
            ADAPTER, DEVICE, bt_dir=self.sb.bt_dir,
            run_fn=make_run(connect_rc=1, connect_out="Failed to connect: org.bluez.Error.Failed br-connection-key-missing"),
        )
        self.assertFalse(miss_res["authenticated"])
        self.assertIn("br-connection-key-missing", miss_res["reason"])

        le_only = self.tool.probe_connection(
            ADAPTER, DEVICE, bt_dir=self.sb.bt_dir,
            run_fn=make_run(btmgmt_out=f"{DEVICE} type LE Public\n"),
        )
        self.assertFalse(le_only["classic_key_verified"])

        repaired = self.tool.probe_connection(
            ADAPTER, DEVICE, bt_dir=self.sb.bt_dir,
            run_fn=make_run(mutate_key=True),
        )
        self.assertTrue(repaired["paired_newly"])
        self.assertFalse(repaired["classic_key_verified"])


if __name__ == "__main__":
    unittest.main()
