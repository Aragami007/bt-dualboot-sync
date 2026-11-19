# Acceptance Report & Verification Summary (Issue #13)

This document records the unprivileged synthetic verification results, integrated handoff checks, target-laptop resource and latency measurements, and the remaining privileged and manual hardware gates for `bt-dualboot-sync`.

> [!IMPORTANT]
> Passing synthetic CI, isolated sandbox measurements, and Gate A (disposable NTFS loop-mount verification) is **not** proof of real dual-boot hardware compatibility. Manual dual-boot hardware switching cycles (Gate B, #14) remain **PENDING USER EXECUTION** before claiming validated hardware support.

---

## 1. Synthetic CI Verification (Strictly Unprivileged)

`.github/workflows/ci.yml` remains strictly unprivileged and synthetic:
- Enforces `test "$(id -u)" -ne 0` (`Refuse to run privileged`).
- Unpacks `chntpw` (`reged`) into a runner temp directory without root.
- Uses only disposable synthetic `SYSTEM` hives (`tests/hive_builder.py`) and temp `/var/lib/bluetooth` / `/var/lib/bt-dualboot-sync` sandboxes (`tests/support.py`); never mounts real disks, touches host Bluetooth, or stores personal keys.

Observed checks after final edits:
- **Syntax checks:**
  - `python3 -c "import ast; ast.parse(open('bt-dualboot-sync').read(), 'bt-dualboot-sync')"` — **PASS**
  - `bash -n install.sh uninstall.sh` — **PASS**
- **Unprivileged NTFS self-test:**
  - `python3 scripts/verify_ntfs_patch.py --self-test` — **PASS** (`mkfs.ntfs`/`ntfscp`/`ntfsinfo` clean MFT check + local in-place patch verified with unchanged inode, mode `0o100640`, size `12288`, `changed_bytes=32`, and `untouched_sha256`).
- **Full synthetic test suite:**
  - `python3 -W ignore::ResourceWarning -m unittest discover -s tests -t . -v` — **PASS (`193` tests in `3.242s`)**, including `tests/test_integrated_handoff.py`:
    - Full handoff lifecycle: Ubuntu re-pair -> `--pairing-trigger` -> `--retry-pending` backoff (`5s`, `30s`) -> direct Ubuntu reboot (`--boot` with unavailable Windows preserving pending push) -> `--shutdown` export -> subsequent Windows re-pair imported on `--boot`.
    - Concurrent races: parallel `--pairing-trigger`, `--retry-pending`, `--shutdown`, and manual runs serialized via `exclusive_sync_lock` with bounded busy handling (`EXIT_BUSY = 2`), retry scheduling on busy triggers, and zero stale writes.
    - Combined edge-case matrix: conflicts/`needs_attention` + `--probe`/`--choose` resolution, disappeared records (no resurrection/deletion propagation), BLE partial/unsupported classification, dirty/read-only/`hiberfil.sys`/Fast Startup write blocks, lost-event reconciliation on `resume` / `bluez_restart`, source-key changes invalidating stale pending plans, interrupted torn-write recovery, zero recurring idle mounts/scans, and zero routine Bluetooth restarts.
    - Deduplicated background journal logging (`state["journal_dedupe"]`) and redacted diagnostics (`--status` reporting connection state separately from key agreement, redacted `sha256:...` fingerprints, remedies, pending age, and all 6 Windows safety checks without auto-probing or auto-reconnecting).
    - Disposable `DESTDIR` packaging & systemd unit verification (`install.sh`, installed `/usr/local/sbin/bt-dualboot-sync --watch-pairing` subprocess, and `uninstall.sh` with `uninstall-skip-stop`).

---

## 2. Target-Laptop Resource & Latency Measurements

Measured on the target laptop against an isolated temporary sandbox (`--bt-dir` and `--state-dir` in `tempfile.TemporaryDirectory()`, never touching `/var/lib/bluetooth`, `/var/lib/bt-dualboot-sync`, or real Windows disks).

### Observed Target Host Environment
- **OS:** Ubuntu 26.04.1 LTS
- **Kernel:** `7.0.0-43-generic`
- **Python:** `3.14.4`
- **BlueZ:** `5.85`
- **systemd:** `systemd 259 (259.9-0ubuntu0.1)`
- **`reged` (`chntpw`):** `reged version 0.1 140201`
- **`ntfs-3g`:** `ntfs-3g 2022.10.3 integrated FUSE 28`

### Idle Resource Footprint (`bt-dualboot-sync --watch-pairing`, 3.0s idle window)
- **Threads:** `1`
- **`VmRSS`:** `36,220 kB` (`~35.4 MiB`)
- **`VmSize`:** `48,744 kB`
- **Idle CPU delta (`/proc/<pid>/stat`):** `utime=0` ticks, `stime=0` ticks (**`0.00%` idle CPU**; blocked in kernel `poll(-1)` with `voluntary_ctxt_switches` constant at `1 -> 1`)
- **Idle I/O delta (`/proc/<pid>/io`):** `rchar=0`, `wchar=0`, `syscr=0`, `syscw=0`, `read_bytes=0`, `write_bytes=0`, `cancelled_write_bytes=0` (**zero recurring disk scans, mounts, reads, or writes when idle**)

### Event-to-Export Latency (Real Kernel `inotify`)
- Measured end-to-end from atomic `os.replace` on `<adapter>/<device>/info` through `InotifyEventSource` + `1.5s` settle window + `--pairing-trigger` (`reged -N` rehearsal -> private backup -> `write_intent` -> 16-byte in-place hive patch -> `reged -x` read-back verification):
  - **Measured latency:** **`1.505s`** (within the ~10s requirement; `0` BlueZ restarts).

---

## 3. Privileged & Manual Gates

Gate A (disposable root NTFS loop-mount verification) has **passed** on the target host; Gate B (manual dual-boot hardware acceptance) remains **PENDING USER EXECUTION** prior to claiming hardware validation:

### Gate A: Root Disposable NTFS Loop-Mount Verification
- **Status:** **PASS** — executed as root on `Katana-15-B13VFK` (2026-11-19) for both `ntfs3` and `ntfs-3g` (exit code `0`).
- **Observed outputs:**
  - `sudo python3 scripts/verify_ntfs_patch.py --driver ntfs3`:
    `PASS [ntfs-loop driver=ntfs3] inode=30 (mft=30), mode=0o100640, size=12288, xattrs=['$LXGID', '$LXMOD', '$LXUID'], changed_bytes=32, untouched_sha256=7bfe02d608457cdb...`
  - `sudo python3 scripts/verify_ntfs_patch.py --driver ntfs-3g`:
    `PASS [ntfs-loop driver=ntfs-3g] inode=67 (mft=67), mode=0o100640, size=12288, xattrs=[], changed_bytes=32, untouched_sha256=7bfe02d608457cdb...`
- **What it verified:** Real NTFS security descriptor (`ntfssecaudit -v`), inode, mode/uid/gid/xattrs, `untouched_sha256`, and unrelated registry values remained unchanged across `O_RDWR` in-place byte patching and unmount/remount cycles on both drivers.

### Gate B: Manual Dual-Boot Hardware Acceptance Matrix (Issue #14)
- **Status:** **PENDING USER EXECUTION** (real dual-boot hardware execution not yet run).
- **Required hardware test matrix:**
  - [ ] At least **10** `Windows -> Ubuntu -> Windows` reboot cycles without re-pairing.
  - [ ] At least **1 re-pair in Windows** followed by switching to Ubuntu and reconnecting cleanly.
  - [ ] At least **1 re-pair in Ubuntu** followed by switching to Windows and reconnecting cleanly (including checking event-to-export journal output).
  - [ ] At least **2 distinct devices**, including verifying which key types **CMF Buds** use in Windows vs. Ubuntu (classic `[LinkKey]` vs. BLE `[LongTermKey]` / `[IdentityResolvingKey]`).
  - [ ] Audio playback confirmed after each switch.
  - [ ] Exact installed Ubuntu, kernel, BlueZ, Windows build, and `reged` versions recorded in the final hardware sign-off.

---

## 4. Known Limitations & Failure Boundaries

- **Non-atomic power loss mid-patch:** In-place registry byte patching is not power-loss atomic. If power fails mid-write and **Windows boots before Ubuntu recovery runs**, Windows may observe an incomplete key. On a subsequent Ubuntu boot without an intervening Windows layout change, `recover_write_intent` verifies safety gates, installation/hive identity, structural offsets, `untouched_sha256`, and current Ubuntu source authorization before repairing a recorded old/new byte mixture; unknown bytes or intervening Windows edits refuse writes (`needs_attention`) and never restore whole-hive backups automatically.
- **BLE / dual-mode devices:** Classic BR/EDR link keys (`[LinkKey]`) only. Dual-mode devices with BLE keys report `partially_supported`; BLE-only devices report `unsupported`.
- **No automatic Windows device creation or deletion sync:** Devices must be paired once in each OS; removed records stay removed.
- **Windows safety restrictions:** BitLocker-encrypted partitions, forced mounts, dirty volumes/hives, Fast Startup (`HiberbootEnabled != 0`), and `hiberfil.sys` presence block Windows writes (conservative policy restriction).
- **Sequential OS usage assumption:** Concurrent raw-disk access (e.g., booting the physical Windows partition inside a VM from Ubuntu) is unsupported.
