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
        self.hive = sandbox.hive
        self.writable = write and sandbox.volume_writable
        self.installation_id = sandbox.installation_id

    def __enter__(self):
        if not self.sb.windows_present:
            raise SystemExit("[bt-dualboot-sync] No readable Windows partition found (BitLocker?). Nothing changed.")
        self.sb.mounts.append((self.device, self.write))
        return self

    def __exit__(self, *exc):
        return False


class FakeBlueZ:
    def __init__(self, sandbox):
        self.sb = sandbox

    def is_active(self):
        return self.sb.bluez_running

    def restart(self):
        self.sb.bluez_actions.append("restart")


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
        self.volume_writable = True
        self.bluez_running = True
        self.boot_id = "00000000-0000-0000-0000-000000000000"
        self.installation_id = None
        self.bluez_actions, self.mounts, self.log = [], [], []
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
        def probe(*a):
            raise AssertionError("connection probe is not part of the v2 behaviour")
        return self.tool.Env(
            bt_dir=self.bt_dir, state_dir=self.state_dir,
            run=self.run_registry_tool,
            mount=lambda device, write: FakeMount(self, device, write),
            bluez=FakeBlueZ(self),
            now=lambda: self.clock,
            boot_id=lambda: self.boot_id,
            probe=probe,
            log=self.log.append)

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
