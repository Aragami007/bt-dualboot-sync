"""Tests for Issue #5: persistent Windows selection, pull-only mode, safety policy, and readiness diagnostics."""
import json
import os
import stat
import subprocess

from tests.hive_builder import Key, build_hive, dword, make_system_hive
from tests.support import ADAPTER, DEVICE, NEW, OLD, OTHER, EngineTestCase, needs_reged, plain, read_bytes

SID = f"{ADAPTER}/{DEVICE}"


@needs_reged
class WindowsSafetyPolicy(EngineTestCase):
    def test_fast_startup_enabled_blocks_write_and_keeps_pending_push(self):
        self.sb.windows_hive({DEVICE: OLD}, hiberboot=1)
        hive_before = read_bytes(self.sb.hive)
        self.sb.ubuntu_record(NEW)
        self.sb.baseline(OLD, boot_id="boot-1")
        self.sb.boot_id = "boot-1"

        rc = self.sb.sync("--no-restart")

        self.assertEqual(0, rc)
        self.assertEqual(hive_before, read_bytes(self.sb.hive))
        self.assertEqual([], self.sb.backups())
        ds = self.sb.state()["devices"][SID]
        self.assertEqual("push", ds["pending"]["direction"])
        self.assertIn("Fast Startup", ds["pending"]["reason"])
        self.assertEqual("pending", self.sb.state()["last_outcome"])

    def test_missing_hiberboot_setting_fails_closed_and_blocks_write(self):
        # Build a hive that has Select\Current and BTHPORT keys, but NO HiberbootEnabled value.
        from tests.hive_builder import binary
        root = Key("ROOT", children=[
            Key("Select", {"Current": dword(1)}),
            Key("ControlSet001", children=[
                Key("Control", children=[Key("Session Manager", children=[Key("Power")])]),
                Key("Services", children=[Key("BTHPORT", children=[Key("Parameters", children=[
                    Key("Keys", children=[Key(ADAPTER.replace(":", "").lower(), {
                        DEVICE.replace(":", "").lower(): binary(bytes.fromhex(OLD))
                    })])
                ])])]),
            ]),
        ])
        with open(self.sb.hive, "wb") as f:
            f.write(build_hive(root))
        hive_before = read_bytes(self.sb.hive)
        self.sb.ubuntu_record(NEW)
        self.sb.baseline(OLD, boot_id="boot-1")
        self.sb.boot_id = "boot-1"

        rc = self.sb.sync("--no-restart")

        self.assertEqual(0, rc)
        self.assertEqual(hive_before, read_bytes(self.sb.hive))
        self.assertEqual([], self.sb.backups())
        self.assertEqual("push", self.sb.state()["devices"][SID]["pending"]["direction"])

    def test_hiberfil_sys_present_blocks_write_without_deleting_file(self):
        self.sb.windows_hive({DEVICE: OLD})
        hiber_path = os.path.join(self.sb.win_root, "hiberfil.sys")
        with open(hiber_path, "wb") as f:
            f.write(b"HIBR")
        hive_before = read_bytes(self.sb.hive)
        self.sb.ubuntu_record(NEW)
        self.sb.baseline(OLD, boot_id="boot-1")
        self.sb.boot_id = "boot-1"

        rc = self.sb.sync("--no-restart")

        self.assertEqual(0, rc)
        self.assertTrue(os.path.exists(hiber_path))
        self.assertEqual(hive_before, read_bytes(self.sb.hive))
        self.assertEqual([], self.sb.backups())
        ds = self.sb.state()["devices"][SID]
        self.assertEqual("push", ds["pending"]["direction"])
        self.assertIn("hiberfil.sys", ds["pending"]["reason"])
        joined_log = "\n".join(self.sb.log)
        self.assertIn("hiberfil.sys", joined_log)
        self.assertIn("policy", joined_log.lower())
        self.assertIn("not proof of an active suspended session", joined_log)

    def test_missing_win_root_fails_closed_and_blocks_write(self):
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.win_root = None
        hive_before = read_bytes(self.sb.hive)
        self.sb.ubuntu_record(NEW)
        self.sb.baseline(OLD, boot_id="boot-1")
        self.sb.boot_id = "boot-1"

        rc = self.sb.sync("--no-restart")

        self.assertEqual(0, rc)
        self.assertEqual(hive_before, read_bytes(self.sb.hive))
        self.assertEqual([], self.sb.backups())
        self.assertEqual("push", self.sb.state()["devices"][SID]["pending"]["direction"])

    def test_already_mounted_rw_without_verified_safety_evidence_blocks_write(self):
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.pre_existing_mount = True
        self.sb.mount_options = ["rw", "relatime"]
        self.sb.mount_evidence_verified = False
        hive_before = read_bytes(self.sb.hive)
        self.sb.ubuntu_record(NEW)
        self.sb.baseline(OLD, boot_id="boot-1")
        self.sb.boot_id = "boot-1"

        rc = self.sb.sync("--no-restart")

        self.assertEqual(0, rc)
        self.assertEqual(hive_before, read_bytes(self.sb.hive))
        self.assertEqual([], self.sb.backups())
        self.assertEqual("push", self.sb.state()["devices"][SID]["pending"]["direction"])

    def test_forced_dirty_and_unknown_volume_states_block_writes(self):
        cases = [
            ("forced", {"mount_options": ["rw", "force"], "dirty_state": "clean"}),
            ("remove_hiberfile", {"mount_options": ["rw", "remove_hiberfile"], "dirty_state": "clean"}),
            ("dirty", {"mount_options": ["rw"], "dirty_state": "dirty"}),
            ("unknown", {"mount_options": ["rw"], "dirty_state": "unknown"}),
            ("missing_id", {"installation_id": None}),
        ]
        for label, attrs in cases:
            with self.subTest(case=label):
                self.setUp()
                self.sb.windows_hive({DEVICE: OLD})
                for k, v in attrs.items():
                    setattr(self.sb, k, v)
                hive_before = read_bytes(self.sb.hive)
                self.sb.ubuntu_record(NEW)
                self.sb.baseline(OLD, boot_id="boot-1")
                self.sb.boot_id = "boot-1"

                self.sb.sync("--no-restart")

                self.assertEqual(hive_before, read_bytes(self.sb.hive))
                self.assertEqual([], self.sb.backups())


@needs_reged
class PersistentWindowsDiscoveryAndSelection(EngineTestCase):
    def _make_extra_hive(self, name, keys):
        d = os.path.join(self.sb.tmp, name)
        os.makedirs(d, exist_ok=True)
        h = os.path.join(d, "SYSTEM")
        raw = {plain(ADAPTER): {plain(k): bytes.fromhex(v) for k, v in keys.items()}}
        with open(h, "wb") as f:
            f.write(make_system_hive(keys=raw))
        return h, d

    def test_parse_lsblk_json_extracts_nested_volumes(self):
        payload = json.dumps({
            "blockdevices": [{
                "name": "/dev/nvme0n1",
                "fstype": None,
                "uuid": None,
                "partuuid": None,
                "mountpoint": None,
                "children": [
                    {"name": "/dev/nvme0n1p3", "fstype": "ntfs", "uuid": "WIN-1", "partuuid": "P-1", "mountpoint": None},
                    {"name": "/dev/nvme0n1p4", "fstype": "BitLocker", "uuid": None, "partuuid": "P-2", "mountpoints": [None]},
                ],
            }]
        })
        vols = self.tool.parse_lsblk_json(payload)
        self.assertEqual(2, len(vols))
        self.assertEqual("/dev/nvme0n1p3", vols[0]["device"])
        self.assertEqual("WIN-1", vols[0]["uuid"])
        self.assertEqual("BitLocker", vols[1]["fstype"])

    def test_skips_non_windows_ntfs_and_persists_uuid_or_partuuid_metadata(self):
        self.sb.installation_id = None
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(NEW)
        self.sb.baseline(OLD, boot_id="boot-1")
        self.sb.boot_id = "boot-1"
        self.sb.volumes = [
            {"device": "/dev/sda1", "fstype": "ntfs", "uuid": "DATA-UUID", "partuuid": "DATA-PART", "has_windows": False},
            {"device": "/dev/nvme0n1p3", "fstype": "ntfs", "uuid": "WIN-UUID-1", "partuuid": "WIN-PART-1", "has_windows": True},
        ]

        rc = self.sb.sync("--no-restart")

        self.assertEqual(0, rc)
        self.assertEqual(NEW, self.sb.windows_key())
        st = self.sb.state()
        self.assertEqual("uuid:WIN-UUID-1", st["installation_id"])
        self.assertEqual("/dev/nvme0n1p3", st["installation_meta"]["device"])
        self.assertEqual("WIN-UUID-1", st["installation_meta"]["uuid"])
        self.assertEqual("WIN-PART-1", st["installation_meta"]["partuuid"])

    def test_persists_partuuid_when_volume_uuid_is_absent(self):
        self.sb.installation_id = None
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(NEW)
        self.sb.baseline(OLD, boot_id="boot-1")
        self.sb.boot_id = "boot-1"
        self.sb.volumes = [
            {"device": "/dev/nvme0n1p3", "fstype": "ntfs", "uuid": None, "partuuid": "WIN-PART-ONLY", "has_windows": True},
        ]

        rc = self.sb.sync("--no-restart")

        self.assertEqual(0, rc)
        self.assertEqual("partuuid:WIN-PART-ONLY", self.sb.state()["installation_id"])

    def test_ambiguous_windows_installations_refused_without_device_or_mutation(self):
        h2, d2 = self._make_extra_hive("win2", {DEVICE: OLD})
        self.sb.windows_hive({DEVICE: OLD})
        hive1_before, hive2_before = read_bytes(self.sb.hive), read_bytes(h2)
        self.sb.ubuntu_record(NEW)
        self.sb.volumes = [
            {"device": "/dev/nvme0n1p3", "fstype": "ntfs", "uuid": "WIN-UUID-1", "partuuid": "P-1"},
            {"device": "/dev/nvme0n1p4", "fstype": "ntfs", "uuid": "WIN-UUID-2", "partuuid": "P-2", "hive": h2, "win_root": d2},
        ]

        rc = self.sb.sync("--no-restart")

        self.assertNotEqual(0, rc)
        self.assertTrue(all(not w for _, w in self.sb.mounts))
        self.assertEqual(hive1_before, read_bytes(self.sb.hive))
        self.assertEqual(hive2_before, read_bytes(h2))
        joined = "\n".join(self.sb.log)
        self.assertIn("/dev/nvme0n1p3", joined)
        self.assertIn("/dev/nvme0n1p4", joined)
        self.assertIn("--device", joined)

    def test_device_flag_selects_and_persists_selection_while_status_and_dry_run_mutate_nothing(self):
        h2, d2 = self._make_extra_hive("win2", {DEVICE: OLD})
        self.sb.installation_id = None
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(NEW)
        self.sb.baseline(OLD, boot_id="boot-1")
        self.sb.boot_id = "boot-1"
        self.sb.volumes = [
            {"device": "/dev/nvme0n1p3", "fstype": "ntfs", "uuid": "WIN-UUID-1", "partuuid": "P-1"},
            {"device": "/dev/nvme0n1p4", "fstype": "ntfs", "uuid": "WIN-UUID-2", "partuuid": "P-2", "hive": h2, "win_root": d2},
        ]

        # --status and --dry-run must NEVER persist selection or mount writable
        before = self.sb.snapshot()
        self.sb.sync("--status", "--device", "/dev/nvme0n1p4")
        self.assertNothingChanged(before)
        self.assertTrue(all(not w for _, w in self.sb.mounts))

        self.sb.sync("--dry-run", "--device", "/dev/nvme0n1p4")
        self.assertNothingChanged(before)
        self.assertTrue(all(not w for _, w in self.sb.mounts))

        # Explicit non-inspect sync with --device persists selection
        rc = self.sb.sync("--device", "/dev/nvme0n1p4", "--no-restart")
        self.assertEqual(0, rc)
        self.assertEqual("uuid:WIN-UUID-2", self.sb.state()["installation_id"])

        # Subsequent sync without --device remembers uuid:WIN-UUID-2
        self.sb.mounts.clear()
        rc2 = self.sb.sync("--no-restart")
        self.assertEqual(0, rc2)
        self.assertIn(("/dev/nvme0n1p4", True), self.sb.mounts)

    def test_changed_installation_on_boot_run_never_records_foreign_windows_key_in_snapshot(self):
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(OLD)
        self.sb.boot_id = "boot-1"
        self.sb.volumes = [
            {"device": "/dev/nvme0n1p3", "fstype": "ntfs", "uuid": "WIN-UUID-1", "partuuid": "P-1"},
        ]
        self.assertEqual(0, self.sb.sync("--no-restart"))
        self.assertEqual("uuid:WIN-UUID-1", self.sb.state()["installation_id"])

        # Boot 2: only foreign Windows installation WIN-UUID-2 with key NEW is attached
        self.sb.boot_id = "boot-2"
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.volumes = [
            {"device": "/dev/sdb3", "fstype": "ntfs", "uuid": "WIN-UUID-2", "partuuid": "P-2"},
        ]
        self.sb.mounts.clear()

        rc = self.sb.sync("--no-restart")

        self.assertNotEqual(0, rc)
        self.assertTrue(all(not w for _, w in self.sb.mounts))
        self.assertEqual(OLD, self.sb.ubuntu_key())
        self.assertEqual(NEW, self.sb.windows_key())
        st = self.sb.state()
        self.assertEqual("uuid:WIN-UUID-1", st["installation_id"])
        self.assertEqual(OLD, st["session_snapshot"][SID]["ubuntu_key"])
        self.assertIsNone(st["session_snapshot"][SID]["windows_key"])

    def test_bitlocker_encrypted_volume_reports_encryption_error(self):
        self.sb.ubuntu_record(OLD)
        self.sb.volumes = [
            {"device": "/dev/nvme0n1p3", "fstype": "BitLocker", "uuid": None, "partuuid": "P-ENC"},
        ]

        rc = self.sb.sync("--no-restart")

        self.assertEqual(self.tool.EXIT_ERROR, rc)
        joined = "\n".join(self.sb.log).lower()
        self.assertIn("bitlocker", joined)


@needs_reged
class PersistentPullOnlyMode(EngineTestCase):
    def test_set_pull_only_persists_across_runs_and_still_allows_pulls_until_unset(self):
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(NEW)
        self.sb.baseline(OLD, boot_id="boot-1")
        self.sb.boot_id = "boot-1"

        rc = self.sb.sync("--set-pull-only")
        self.assertEqual(0, rc)
        self.assertEqual([], self.sb.mounts)
        settings_path = os.path.join(self.sb.state_dir, "settings.json")
        self.assertTrue(os.path.isfile(settings_path))
        self.assertEqual(0o600, stat.S_IMODE(os.stat(settings_path).st_mode))

        # Boot/shutdown/manual run without --pull-only still refuses Windows write & mounts RO
        rc = self.sb.sync("--no-restart")
        self.assertEqual(0, rc)
        self.assertEqual(OLD, self.sb.windows_key())
        self.assertEqual([(None, False)], self.sb.mounts)
        self.assertEqual("push", self.sb.state()["devices"][SID]["pending"]["direction"])

        # Subsequent boot run with Windows newer still pulls Windows -> Ubuntu
        self.sb.bluez_running = False
        dev2 = "11:22:33:44:55:66"
        self.sb.windows_hive({DEVICE: OLD, dev2: OTHER})
        self.sb.ubuntu_record(OLD, device=dev2)
        st = self.sb.state()
        st["devices"][f"{ADAPTER}/{dev2}"] = {"baseline": OLD, "pending": None}
        with open(os.path.join(self.sb.state_dir, "state.json"), "w") as f:
            json.dump(st, f)
        self.sb.boot_id = "boot-2"
        self.sb.mounts.clear()
        self.assertEqual(0, self.sb.sync("--no-restart"))
        self.assertEqual(OTHER, self.sb.ubuntu_key(device=dev2))
        self.assertEqual([(None, False)], self.sb.mounts)

        # Unset persistent pull-only -> next run writes pending push to Windows
        self.assertEqual(0, self.sb.sync("--unset-pull-only"))
        self.sb.mounts.clear()
        self.assertEqual(0, self.sb.sync("--no-restart"))
        self.assertEqual(NEW, self.sb.windows_key())
        self.assertEqual([(None, True)], self.sb.mounts)

    def test_status_and_dry_run_never_mutate_pull_only_settings(self):
        before = self.sb.snapshot()
        for flag in ("--status", "--dry-run"):
            with self.subTest(flag=flag):
                rc = self.sb.sync("--set-pull-only", flag)
                self.assertNotEqual(0, rc)
                self.assertNothingChanged(before)

    def test_corrupt_settings_file_fails_closed_against_windows_writes(self):
        os.makedirs(self.sb.state_dir, mode=0o700, exist_ok=True)
        with open(os.path.join(self.sb.state_dir, "settings.json"), "w") as f:
            f.write("{corrupt")
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(NEW)
        self.sb.baseline(OLD, boot_id="boot-1")
        self.sb.boot_id = "boot-1"

        rc = self.sb.sync("--no-restart")

        self.assertNotEqual(0, rc)
        self.assertEqual(OLD, self.sb.windows_key())
        self.assertTrue(all(not w for _, w in self.sb.mounts))


@needs_reged
class DiagnosticsFailuresAndBLE(EngineTestCase):
    def _write_ble_info(self, device=DEVICE, adapter=ADAPTER, link_key=None,
                        sections=("[LongTermKey]", "[IdentityResolvingKey]")):
        d = os.path.join(self.sb.bt_dir, adapter, device)
        os.makedirs(d, exist_ok=True)
        parts = [f"[General]\nName=BLE Headset\nTrusted=true\n"]
        if link_key:
            parts.append(f"[LinkKey]\nKey={link_key}\nType=4\nPINLength=0\n")
        for sec in sections:
            parts.append(f"{sec}\nKey={'AB' * 16}\n")
        with open(os.path.join(d, "info"), "w") as f:
            f.write("\n".join(parts))

    def test_registry_export_failure_is_distinguished_from_empty_key_store(self):
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(OLD)
        self.sb.baseline(OLD, boot_id="boot-1")
        self.sb.boot_id = "boot-1"

        for case in ("nonzero", "empty_file", "corrupt_text"):
            with self.subTest(case=case):
                self.sb.log.clear()
                env = self.sb.env()
                orig_run = env.run

                def fake_run(cmd, **kw):
                    if cmd[0] == "reged" and "-x" in cmd and "Keys" in cmd[4]:
                        out_path = cmd[5]
                        if case == "nonzero":
                            return subprocess.CompletedProcess(cmd, 1, "", "reged failed")
                        if case == "empty_file":
                            open(out_path, "w").close()
                            return subprocess.CompletedProcess(cmd, 0, "", "")
                        with open(out_path, "w") as f:
                            f.write("NOT A REG FILE\n")
                        return subprocess.CompletedProcess(cmd, 0, "", "")
                    return orig_run(cmd, **kw)

                env.run = fake_run
                rc = self.tool.run_sync(self.tool.parse_args(["--no-restart"]), env)
                self.assertEqual(self.tool.EXIT_ERROR, rc)
                joined = "\n".join(self.sb.log).lower()
                self.assertIn("export", joined)
                # Must NOT treat failed export as "device removed in Windows"
                self.assertNotEqual("missing", self.sb.state()["devices"][SID].get("outcome"))

        # Contrast with genuinely empty Windows key store
        self.sb.windows_hive({})
        self.sb.log.clear()
        rc = self.sb.sync("--no-restart")
        self.assertEqual(0, rc)
        self.assertEqual("missing", self.sb.state()["devices"][SID]["outcome"])

    def test_ble_devices_report_partially_supported_and_unsupported_without_leaking_keys(self):
        dev_ble_only = "22:33:44:55:66:77"
        dev_win_ble_only = "33:44:55:66:77:88"
        dev_dual_win_ble = "44:55:66:77:88:99"

        # Classic + BlueZ [LongTermKey]/[SlaveLongTermKey]/[LocalSignatureKey] on SID
        self._write_ble_info(device=DEVICE, link_key=NEW,
                             sections=("[LongTermKey]", "[SlaveLongTermKey]", "[LocalSignatureKey]"))
        # BLE-only on Ubuntu
        self._write_ble_info(device=dev_ble_only, link_key=None,
                             sections=("[LongTermKey]", "[IdentityResolvingKey]"))
        # Dual-mode and BLE-only on Windows via custom hive
        from tests.hive_builder import binary
        root = Key("ROOT", children=[
            Key("Select", {"Current": dword(1)}),
            Key("ControlSet001", children=[
                Key("Control", children=[Key("Session Manager", children=[Key("Power", {"HiberbootEnabled": dword(0)})])]),
                Key("Services", children=[Key("BTHPORT", children=[Key("Parameters", children=[
                    Key("Keys", children=[Key(
                        plain(ADAPTER),
                        values={
                            plain(DEVICE): binary(bytes.fromhex(NEW)),
                            plain(dev_dual_win_ble): binary(bytes.fromhex(OLD)),
                        },
                        children=[
                            Key(plain(dev_win_ble_only), {"LTK": binary(bytes(16))}),
                            Key(plain(dev_dual_win_ble), {"LTK": binary(bytes(16))}),
                        ],
                    )])
                ])])]),
            ]),
        ])
        with open(self.sb.hive, "wb") as f:
            f.write(build_hive(root))
        self.sb.ubuntu_record(OLD, device=dev_dual_win_ble, name="Dual Earbuds")

        rc = self.sb.sync("--no-restart")

        self.assertEqual(0, rc)
        st = self.sb.state()
        self.assertEqual("partially_supported", st["devices"][SID]["outcome"])
        self.assertEqual("partially_supported", st["devices"][f"{ADAPTER}/{dev_dual_win_ble}"]["outcome"])
        self.assertEqual("unsupported", st["devices"][f"{ADAPTER}/{dev_ble_only}"]["outcome"])
        self.assertEqual("unsupported", st["devices"][f"{ADAPTER}/{dev_win_ble_only}"]["outcome"])

        self.sb.log.clear()
        self.sb.sync("--status")
        joined = "\n".join(self.sb.log)
        self.assertIn("partially_supported", joined)
        self.assertIn("unsupported", joined)
        for secret in (OLD, NEW, "AB" * 16):
            self.assertNotIn(secret, joined)

    def test_status_reports_installation_safety_checks_pending_age_last_sync_and_exit_categories(self):
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(OLD)
        self.sb.boot_id = "boot-1"
        self.sb.clock = 1_700_000_000
        self.sb.volumes = [
            {"device": "/dev/nvme0n1p3", "fstype": "ntfs", "uuid": "WIN-UUID-1", "partuuid": "P-1"},
        ]
        # Successful sync records last_successful_sync_at
        self.assertEqual(0, self.sb.sync("--no-restart"))
        self.assertEqual(1_700_000_000, self.sb.state()["last_successful_sync_at"])

        # Re-pair in Ubuntu while Fast Startup is enabled -> pending push created at t=1_700_000_000
        self.sb.ubuntu_record(NEW)
        self.sb.windows_hive({DEVICE: OLD}, hiberboot=1)
        self.assertEqual(0, self.sb.sync("--no-restart"))

        # Check status 125 seconds later -> shows age, reason, safety checks, installation, last sync, exit category
        self.sb.clock = 1_700_000_125
        self.sb.log.clear()
        rc = self.sb.sync("--status")
        self.assertEqual(0, rc)
        joined = "\n".join(self.sb.log)
        self.assertIn("uuid:WIN-UUID-1", joined)
        self.assertIn("fast_startup_disabled", joined)
        self.assertIn("hiberfil_absent", joined)
        self.assertIn("mount_safety", joined)
        self.assertIn("export_pending", joined)
        self.assertIn("125s", joined)
        self.assertIn("Fast Startup", joined)
        self.assertIn("exit category: pending", joined)
        for secret in (OLD, NEW):
            self.assertNotIn(secret, joined)

    def test_status_reports_needs_attention_reason_and_remedy_without_printing_keys(self):
        self.sb.windows_hive({DEVICE: NEW})
        self.sb.ubuntu_record(OLD)
        self.sb.log.clear()

        self.sb.sync("--status")

        joined = "\n".join(self.sb.log)
        self.assertIn("needs_attention", joined)
        self.assertIn("remedy:", joined)
        self.assertIn("exit category: needs_attention", joined)
        for secret in (OLD, NEW):
            self.assertNotIn(secret, joined)

    def test_changed_installation_refused_even_when_keys_match_or_no_devices_exist(self):
        for case in ("matching_keys", "empty_devices"):
            with self.subTest(case=case):
                self.setUp()
                self.sb.clock = 1_700_000_000
                self.sb.boot_id = "boot-1"
                if case == "matching_keys":
                    self.sb.windows_hive({DEVICE: OLD})
                    self.sb.ubuntu_record(OLD)
                else:
                    self.sb.windows_hive({})
                self.sb.volumes = [
                    {"device": "/dev/nvme0n1p3", "fstype": "ntfs", "uuid": "WIN-UUID-1", "partuuid": "P-1"},
                ]
                self.assertEqual(0, self.sb.sync("--no-restart"))
                self.assertEqual(1_700_000_000, self.sb.state()["last_successful_sync_at"])

                # Foreign installation appears in boot-2, even with matching keys or empty stores
                self.sb.boot_id = "boot-2"
                self.sb.clock = 1_700_000_500
                self.sb.volumes = [
                    {"device": "/dev/sdb3", "fstype": "ntfs", "uuid": "WIN-UUID-2", "partuuid": "P-2"},
                ]
                self.sb.mounts.clear()
                self.sb.log.clear()

                rc = self.sb.sync("--no-restart")

                self.assertEqual(self.tool.EXIT_NEEDS_ATTENTION, rc)
                self.assertTrue(all(not w for _, w in self.sb.mounts))
                st = self.sb.state()
                self.assertEqual("uuid:WIN-UUID-1", st["installation_id"])
                self.assertEqual("needs_attention", st["last_outcome"])
                self.assertEqual(1_700_000_000, st["last_successful_sync_at"])
                self.assertIn("changed", "\n".join(self.sb.log).lower())

    def test_dry_run_with_corrupt_settings_returns_exit_error(self):
        os.makedirs(self.sb.state_dir, mode=0o700, exist_ok=True)
        with open(os.path.join(self.sb.state_dir, "settings.json"), "w") as f:
            f.write("{corrupt")
        self.sb.windows_hive({DEVICE: OLD})
        self.sb.ubuntu_record(OLD)

        rc = self.sb.sync("--dry-run")

        self.assertEqual(self.tool.EXIT_ERROR, rc)
        self.assertTrue(all(not w for _, w in self.sb.mounts))




