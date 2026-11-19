"""Disposable stores and controlled external effects for driving the sync engine in tests.

Nothing here touches a real disk, real Bluetooth or a personal hive: every path lives in a
private temp dir, and subprocess is blocked for the whole test except the registry tool
(`reged`) acting on files inside that temp dir.
"""
import importlib.machinery
import importlib.util
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from tests.hive_builder import make_system_hive

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOL_PATH = os.path.join(ROOT, "bt-dualboot-sync")
PREFIX = "HKEY_LOCAL_MACHINE\\SYSTEM"
ADAPTER = "00:11:22:33:44:55"
DEVICE = "AA:BB:CC:DD:EE:FF"
OLD, NEW, OTHER = "00" * 16, "11" * 16, "22" * 16

_real_run = subprocess.run
_real_popen = subprocess.Popen
_registry_tool_running = []  # non-empty only while the sandboxed registry tool executes


def _guarded_popen(*args, **kw):
    if not _registry_tool_running:
        raise AssertionError(f"test attempted a real external command: {args[:1]}")
    return _real_popen(*args, **kw)
needs_reged = unittest.skipUnless(shutil.which("reged") or os.environ.get("CI"),
                                  "reged (chntpw) not installed")


def load_tool():
    loader = importlib.machinery.SourceFileLoader("bt_dualboot_sync", TOOL_PATH)
    spec = importlib.util.spec_from_loader("bt_dualboot_sync", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def read_bytes(path):
    with open(path, "rb") as f:
        return f.read()


def reged_export(hive, key, tmp):
    out = os.path.join(tmp, "export.reg")
    _registry_tool_running.append(1)
    try:
        _real_run(["reged", "-x", hive, PREFIX, key, out], check=True, stdin=subprocess.DEVNULL,
                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    finally:
        _registry_tool_running.pop()
    with open(out, encoding="utf-8", errors="replace") as f:
        return f.read()


class FakeMount:
    """Stands in for the Windows partition: records what was asked, exposes a sandbox hive."""

    def __init__(self, sandbox, device, write):
        self.sb, self.device, self.write = sandbox, device, write
        vol = None
        if sandbox.volumes is not None and device is not None:
            vol = next((v for v in sandbox.volumes if v.get("device") == device), None)
        self.vol = vol
        if vol is not None:
            self.hive = vol.get("hive", sandbox.hive)
            self.win_root = vol.get("win_root", os.path.dirname(self.hive) if self.hive else sandbox.win_root)
            vol_writable = vol.get("volume_writable", sandbox.volume_writable)
            self.writable = write and vol_writable
            self.write_capable = vol_writable
            self.uuid = vol.get("uuid")
            self.partuuid = vol.get("partuuid")
            if "installation_id" in vol:
                self.installation_id = vol["installation_id"]
            elif self.uuid:
                self.installation_id = f"uuid:{self.uuid}"
            elif self.partuuid:
                self.installation_id = f"partuuid:{self.partuuid}"
            else:
                self.installation_id = None
            self.dirty_state = vol.get("dirty_state", sandbox.dirty_state)
            self.pre_existing_mount = vol.get("pre_existing_mount", sandbox.pre_existing_mount)
            self.mount_evidence_verified = vol.get("mount_evidence_verified", sandbox.mount_evidence_verified)
            mopts = vol.get("mount_options", sandbox.mount_options)
            self.mount_options = list(mopts) if mopts is not None else (["rw"] if self.writable else ["ro"])
        else:
            self.hive = sandbox.hive
            self.win_root = sandbox.win_root
            self.writable = write and sandbox.volume_writable
            self.write_capable = sandbox.volume_writable
            self.uuid = None
            self.partuuid = None
            self.installation_id = sandbox.installation_id
            self.dirty_state = sandbox.dirty_state
            self.pre_existing_mount = sandbox.pre_existing_mount
            self.mount_evidence_verified = sandbox.mount_evidence_verified
            if sandbox.mount_options is not None:
                self.mount_options = list(sandbox.mount_options)
            else:
                self.mount_options = ["rw"] if self.writable else ["ro"]

    def __enter__(self):
        if not self.sb.windows_present:
            raise SystemExit("[bt-dualboot-sync] No readable Windows partition found (BitLocker?). Nothing changed.")
        if self.vol is not None:
            fstype = (self.vol.get("fstype") or "").lower()
            if fstype == "bitlocker" or self.vol.get("encrypted"):
                raise SystemExit(f"[bt-dualboot-sync] Volume {self.device} is BitLocker-encrypted.")
            if self.vol.get("has_windows") is False:
                raise SystemExit(f"[bt-dualboot-sync] Volume {self.device} has no Windows registry hive.")
            if self.vol.get("unreadable"):
                raise SystemExit(f"[bt-dualboot-sync] Volume {self.device} is unreadable.")
        self.sb.mounts.append((self.device, self.write))
        return self

    def __exit__(self, *exc):
        return False


class FakeBlueZ:
    def __init__(self, sandbox):
        self.sb = sandbox

    def is_active(self):
        return self.sb.bluez_running

    def stop(self):
        if self.sb.on_bluez_stop is not None:
            self.sb.on_bluez_stop()
        self.sb.bluez_running = False
        self.sb.bluez_actions.append("stop")

    def start(self):
        self.sb.bluez_running = True
        if self.sb.bluez_auto_enable:
            if isinstance(self.sb.bluez_powered, dict):
                for k in list(self.sb.bluez_powered):
                    self.sb.bluez_powered[k] = True
            else:
                self.sb.bluez_powered = True
        self.sb.bluez_actions.append("start")

    def get_powered(self, adapter=None):
        if not self.sb.bluez_running:
            return None
        if isinstance(self.sb.bluez_powered, dict):
            return self.sb.bluez_powered.get(adapter, True)
        return bool(self.sb.bluez_powered)

    def set_powered(self, adapter, powered):
        self.sb.bluez_actions.append(f"set_powered:{adapter}:{powered}")
        if isinstance(self.sb.bluez_powered, dict):
            self.sb.bluez_powered[adapter] = bool(powered)
        else:
            self.sb.bluez_powered = bool(powered)

    def restart(self):
        self.sb.bluez_actions.append("restart")


class FakeRetryScheduler:
    """Records one-shot retry schedule/cancel calls without touching host systemd."""

    def __init__(self, sandbox):
        self.sb = sandbox

    def schedule(self, delay_seconds):
        self.sb.retry_events.append(("schedule", delay_seconds, self.sb.clock))
        self.sb.scheduled_retries.append(delay_seconds)
        self.sb.active_retry_delay = delay_seconds
        return True

    def cancel(self):
        self.sb.retry_events.append(("cancel", None, self.sb.clock))
        self.sb.retry_cancellations += 1
        self.sb.active_retry_delay = None


class Sandbox:
    def __init__(self, test, tool):
        self.tool = tool
        self.tmp = tempfile.mkdtemp(prefix="btsync-test-")
        test.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.bt_dir = os.path.join(self.tmp, "bluetooth")
        self.state_dir = os.path.join(self.tmp, "state")
        self.hive = os.path.join(self.tmp, "windows", "SYSTEM")
        os.makedirs(os.path.dirname(self.hive))
        self.windows_present = True
        self.volumes = None
        self.volume_writable = True
        self.win_root = os.path.dirname(self.hive)
        self.dirty_state = "clean"
        self.mount_options = None
        self.pre_existing_mount = False
        self.mount_evidence_verified = True
        self.bluez_running = True
        self.bluez_powered = True
        self.bluez_auto_enable = False
        self.on_bluez_stop = None
        self.boot_id = "00000000-0000-0000-0000-000000000000"
        self.installation_id = "sandbox-win-1"
        self.lock_timeout = 0.05
        self.lock_fn = None
        self.probe_fn = None
        self.connection_state_fn = None
        self.bluez_actions, self.mounts, self.log = [], [], []
        self.retry_events, self.scheduled_retries = [], []
        self.retry_cancellations = 0
        self.active_retry_delay = None
        self.retry_jitter_fn = lambda: 0.0
        self.retry_scheduler = FakeRetryScheduler(self)
        self.clock = 1_700_000_000
        self.windows_hive()

    # ---- arranging the stores
    def windows_hive(self, keys=None, **kw):
        """(Re)build the Windows hive; keys = {device 'AA:..': hex key}."""
        keys = {plain(ADAPTER): {plain(d): bytes.fromhex(k) for d, k in (keys or {}).items()}}
        with open(self.hive, "wb") as f:
            f.write(make_system_hive(keys=keys, **kw))

    def ubuntu_record(self, key, device=DEVICE, adapter=ADAPTER, name="Noise 3", key_type=4):
        d = os.path.join(self.bt_dir, adapter, device)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "info"), "w") as f:
            f.write(f"[General]\nName={name}\nTrusted=true\nBlocked=false\n\n"
                    f"[LinkKey]\nKey={key}\nType={key_type}\nPINLength=0\n")

    def baseline(self, key, device=DEVICE, adapter=ADAPTER, boot_id=None):
        os.makedirs(self.state_dir, mode=0o700, exist_ok=True)
        import json
        sid = f"{adapter}/{device}"
        st = {
            "version": 4,
            "installation_id": self.installation_id,
            "boot_id": boot_id,
            "session_snapshot": {},
            "devices": {sid: {"baseline": key, "pending": None}},
            "write_intent": None,
            "last_outcome": None,
        }
        if boot_id is not None:
            st["session_snapshot"][sid] = {
                "boot_ubuntu_key": key,
                "expected_ubuntu_key": key,
                "ubuntu_key": key,
                "windows_key": key,
                "recorded_at": self.clock,
            }
        with open(os.path.join(self.state_dir, "state.json"), "w") as f:
            json.dump(st, f)

    def v2_baseline(self, key, device=DEVICE, adapter=ADAPTER):
        os.makedirs(self.state_dir, exist_ok=True)
        import json
        with open(os.path.join(self.state_dir, "state.json"), "w") as f:
            json.dump({f"{adapter}/{device}": key}, f)

    # ---- observing what each OS would see afterwards
    def ubuntu_key(self, device=DEVICE, adapter=ADAPTER):
        p = os.path.join(self.bt_dir, adapter, device, "info")
        if not os.path.exists(p):
            return None
        with open(p) as f:
            m = re.search(r"^Key=([0-9A-F]{32})$", f.read(), re.M)
        return m.group(1) if m else None

    def ubuntu_info(self, device=DEVICE, adapter=ADAPTER):
        with open(os.path.join(self.bt_dir, adapter, device, "info")) as f:
            return f.read()

    def windows_key(self, device=DEVICE, control_set="ControlSet001"):
        text = reged_export(self.hive, f"\\{control_set}\\Services\\BTHPORT\\Parameters\\Keys", self.tmp)
        m = re.search(rf'"{plain(device)}"=hex:([0-9a-f,]+)', text)
        return m.group(1).replace(",", "").upper() if m else None

    def state(self):
        import json
        p = os.path.join(self.state_dir, "state.json")
        if not os.path.exists(p):
            return None
        with open(p) as f:
            return json.load(f)

    def backups(self):
        b = os.path.join(self.state_dir, "backups")
        return sorted(os.listdir(b)) if os.path.isdir(b) else []

    def snapshot(self):
        """Every file under the sandbox, for 'nothing changed' assertions."""
        out = {}
        for base, _, files in os.walk(self.tmp):
            for n in files:
                p = os.path.join(base, n)
                if n != "export.reg":
                    out[p] = read_bytes(p)
        return out

    # ---- running the engine
    def run_registry_tool(self, cmd, check=False, **kw):
        if cmd[0] == "sync":
            return subprocess.CompletedProcess(cmd, 0, "", "")
        paths = [a for a in cmd[1:] if a.startswith("/")]
        if cmd[0] != "reged" or any(not p.startswith(tempfile.gettempdir() + os.sep) for p in paths):
            raise AssertionError(f"test refused to run {cmd!r}: only reged on temp files is allowed")
        _registry_tool_running.append(1)
        try:
            return _real_run(cmd, check=check, text=True, stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kw)
        finally:
            _registry_tool_running.pop()

    def env(self):
        def default_probe(*a):
            raise AssertionError("connection probe must not run outside explicit --probe")
        kw = dict(
            bt_dir=self.bt_dir, state_dir=self.state_dir,
            run=self.run_registry_tool,
            mount=lambda device, write: FakeMount(self, device, write),
            bluez=FakeBlueZ(self),
            now=lambda: self.clock,
            boot_id=lambda: self.boot_id,
            probe=self.probe_fn or default_probe,
            connection_state=self.connection_state_fn,
            log=self.log.append,
            lock=self.lock_fn or (lambda sd: self.tool.exclusive_sync_lock(sd, timeout=self.lock_timeout)),
            retry_scheduler=self.retry_scheduler,
            retry_jitter=self.retry_jitter_fn,
        )
        if self.volumes is not None:
            kw["discover_volumes"] = lambda: [dict(v) for v in self.volumes]
        return self.tool.Env(**kw)

    def sync(self, *argv):
        return self.tool.main(list(argv), self.env())


def plain(mac):
    return mac.replace(":", "").lower()


class EngineTestCase(unittest.TestCase):
    """Blocks every real external effect, then hands out a disposable Sandbox."""

    def setUp(self):
        self.tool = load_tool()
        p = mock.patch("subprocess.Popen", _guarded_popen)  # run()/check_output() go through it
        p.start()
        self.addCleanup(p.stop)
        # Poison the host defaults: an engine that ignores the injected Env fails instead of
        # reading /var/lib/bluetooth or writing /var/lib/bt-dualboot-sync.
        for name in ("BT_DIR", "STATE_DIR"):
            p = mock.patch.object(self.tool, name, "/nonexistent/host-guard/" + name)
            p.start()
            self.addCleanup(p.stop)
        self.sb = Sandbox(self, self.tool)

    def assertNothingChanged(self, before):
        self.assertEqual(before, self.sb.snapshot())
